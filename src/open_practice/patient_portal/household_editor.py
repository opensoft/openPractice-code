"""Optional invitation-free enrollment for the synthetic SQL portal.

Use synthetic display labels only. No demographics, contact details, patient
identifiers, clinical data or authority claims beyond the relationship.
The host owns the transaction and binds the scope to a verified identity.
"""

import json

from .accounts import Member
from .family_intake import family_forms
from .views import text
from .workflows import digest, opaque, require


def install(db):
    db.execute("""
        CREATE TABLE IF NOT EXISTS household_drafts(
            practice TEXT NOT NULL, office TEXT NOT NULL, actor TEXT NOT NULL,
            revision TEXT NOT NULL UNIQUE, entries TEXT NOT NULL,
            PRIMARY KEY(practice,office,actor)
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS registration_labels(
            receipt TEXT PRIMARY KEY, label TEXT NOT NULL
        )
    """)


def review_labels(access, api, staff):
    """Return synthetic display labels only for pending requests in this office."""
    access._reviewer(api, staff)
    return {r["receipt"]: r["label"] for r in api.sql(
        "SELECT i.receipt,l.label FROM family_intake i JOIN registration_labels l ON l.receipt=i.receipt "
        "WHERE i.practice=? AND i.office=? AND i.patient IS NULL AND i.withdrawn IS NULL AND i.purpose='register'",
        access.practice, access.office)}


def _submitted(api, access, actor):
    # A registry match alone must not change what the household sees. Only
    # display labels supplied by this identity, never the registry's names.
    return api.sql(
        "SELECT i.receipt,l.label,i.withdrawn FROM family_intake i "
        "JOIN registration_labels l ON l.receipt=i.receipt "
        "WHERE i.practice=? AND i.office=? AND i.actor=? AND i.purpose='register' "
        "AND NOT EXISTS (SELECT 1 FROM family_access a WHERE a.receipt=i.receipt) "
        "ORDER BY i.rowid", access.practice, access.office, actor)


def submitted_panel(access, view, actor):
    items = []
    for row in _submitted(view.owner, access, actor):
        if row["withdrawn"] is None:
            label = row["label"]
            action = view.form(f"Withdraw registration for {label}", "family_withdraw",
                               revision=digest(row["receipt"]))
            items.append(f'<li>{text(label)} · Submitted for review{action}</li>')
    if not items:
        return ""
    view.owner.audit(actor, None, "registration_status", "displayed")
    return "<h3>Pending registrations</h3><ul>" + "".join(items) + "</ul>"


def withdraw(access, view, actor, data):
    """The owner transaction serializes withdrawal with matching and approval."""
    require(set(data) == {"op", "guard", "csrf_token", "revision"})
    api = view.owner
    row = next((r for r in _submitted(api, access, actor) if digest(r["receipt"]) == data["revision"]), None)
    require(row is not None)
    if row["withdrawn"] is None:
        api.sql("UPDATE family_intake SET withdrawn=? WHERE receipt=?", api.now, row["receipt"])
        api.audit(actor, None, "registration", "withdrawn")


def _edit(entries, op, data):
    if op == "family_undo":
        require(entries)
        entries.pop()
        return
    name, relationship = data["label"].strip(), data["relationship"]
    require(0 < len(name) <= 80 and name.isprintable())
    require(relationship in ("self", "dependent"))
    require(relationship != "self" or all(row[1] != "self" for row in entries))
    entries.append([name, relationship, opaque()])


def _render(view, revision, entries):
    listing = "".join(f"<li>{text(label)} · {role}</li>" for label, role, _ in entries)
    content = ("<h2>Register new patients</h2><p>Add yourself, dependents or both. "
               "Use synthetic names only.</p>")
    if entries:
        content += "<ol>" + listing + "</ol>"
        content += view.form("Remove last person", "family_undo", revision=revision)
    options = '<option value="dependent">Dependent</option>'
    if not any(row[1] == "self" for row in entries):
        options = '<option value="self">Myself</option>' + options
    fields = ('<label>Display name<input name="label" maxlength="80" required autocomplete="off"></label>'
              '<label>Relationship<select name="relationship">' + options + '</select></label>')
    content += view.form("Add person", "family_add", fields=fields, revision=revision)
    if entries:
        content += ("<p>Check each name and relationship. The practice reviews each person separately.</p>"
                    + view.form("Submit registration", "family_register", revision=revision))
    return view.page(content + view.form("Back to My Accounts", "home"))


def edit_household(access, view, actor, op, data, *, accounts):
    """Return to current accounts after submission, including a stale retry."""
    api = view.owner
    scope = access.practice, access.office, actor
    expected = {"op", "guard", "csrf_token"}
    if op != "family_review":
        expected.add("revision")
    if op == "family_add":
        expected.update(("label", "relationship"))
    require(set(data) == expected)
    if op == "family_register" and api.sql(
        "SELECT 1 FROM family_intake i JOIN registration_labels l ON i.receipt=l.receipt "
        "WHERE i.practice=? AND i.office=? AND i.actor=? AND i.submission=? AND i.purpose='register'",
        *scope, digest(data["revision"]),
    ).fetchone():
        return accounts(view, actor, "Registration submitted previously. No new request was created.")
    row = api.sql("SELECT revision,entries FROM household_drafts WHERE practice=? AND office=? AND actor=?",
                  *scope).fetchone()
    if row is None:
        require(op == "family_review")
        revision, entries = opaque(), []
        api.sql("INSERT INTO household_drafts VALUES(?,?,?,?,?)", *scope, revision, "[]")
    else:
        revision, entries = row["revision"], json.loads(row["entries"])
    if op == "family_review":
        return _render(view, revision, entries)
    require(data["revision"] == revision)
    if op == "family_register":
        members = [Member(ref, relationship) for _, relationship, ref in entries]
        forms = family_forms(members)
        receipts = access.submit(api, view.ctx.identity, revision, forms)
        for receipt, entry in zip(receipts, entries):
            api.sql("INSERT INTO registration_labels VALUES(?,?)", receipt, entry[0])
        api.sql("DELETE FROM household_drafts WHERE revision=?", revision)
        return accounts(view, actor, "Registration submitted for practice review.")
    require(op in ("family_add", "family_undo"))
    _edit(entries, op, data)
    updated = opaque()
    api.sql("UPDATE household_drafts SET revision=?,entries=? WHERE revision=?",
            updated, json.dumps(entries), revision)
    return _render(view, updated, entries)
