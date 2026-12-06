"""Factual practice ownership and its practice-local notifications."""

import hmac

from .context import RegistryActor
from .fact_commands import parse_read_date
from .transport import ApiFault, closed_fields, opaque_id


CAPABILITY = "practice.owner.update"
MANAGER_ROLE = "practice_manager"
OWNER_LINK = "Registry Owner Link"
NOTICE = "Registry Owner Link Notice"
NOTICE_ROLES = (MANAGER_ROLE, "controller_or_office_manager", "outside_accountant")
PAGE_SIZE = 25


def parse_record(payload):
    closed_fields(payload, {"practice_id", "action", "owner_party_id", "effective_on", "source_ref"})
    if payload["action"] != "record":
        raise ApiFault(400, "invalid_request")
    return opaque_id(payload["owner_party_id"]), parse_read_date({"as_of": payload["effective_on"]}), opaque_id(payload["source_ref"])


def manager(practice, *, for_update=False):
    from .frappe_context import authorize_request

    actor = authorize_request(practice_id=practice, capability=CAPABILITY, for_update=for_update)
    if actor.role != MANAGER_ROLE:
        raise ApiFault(403, "permission_denied")
    return actor


def _recipients(practice, *, user=None, for_update=False):
    import frappe

    bindings = frappe.db.get_values(
        "Registry Roster Binding", {"practice": practice, "active": 1, "actor_kind": "human"},
        ["name", "user", "party_id"], as_dict=True, order_by="name asc", for_update=for_update,
    )
    counts = {}
    for row in bindings:
        counts[row.user] = counts.get(row.user, 0) + 1
    candidates = {row.name: row for row in bindings if counts[row.user] == 1 and (user is None or user == row.user)}
    if not candidates:
        return {}
    enabled = {row[0] for row in frappe.db.get_values(
        "User", {"name": ["in", sorted({row.user for row in candidates.values()})], "enabled": 1},
        "name", for_update=for_update,
    )}
    grants = frappe.db.get_values(
        "Registry Staff Grant", {"roster_binding": ["in", sorted(candidates)],
                                 "role": ["in", NOTICE_ROLES], "active": 1},
        ["roster_binding", "role"], as_dict=True, order_by="name asc", for_update=for_update,
    )
    recipients = {}
    for grant in grants:
        row = candidates[grant.roster_binding]
        if row.user in enabled:
            recipients.setdefault(row.name, RegistryActor(
                roster_id=row.name, party_id=row.party_id, role=grant.role, practice_id=practice, office_id=None,
            ))
    return recipients


def notice_reader(practice, *, for_update=False):
    from .frappe_context import require_staff_session

    recipients = _recipients(practice, user=require_staff_session(), for_update=for_update)
    if len(recipients) != 1:
        raise ApiFault(403, "permission_denied")
    return next(iter(recipients.values()))


def _project(row):
    return {
        "owner_link_id": row.name, "organization_party_id": row.organization_party,
        "owner_party_id": row.owner_party, "effective_on": str(row.effective_on),
        "source_ref": row.source_ref, "recorded_role": row.recorded_role,
        "first_record": bool(row.first_record), "audit_event_id": row.audit_event,
    }


def record(actor, payload, *, key, tokens, request_id):
    """Store a dated link and fan out nonclinical notices under the practice lock."""
    import frappe
    from . import audit

    owner, day, source_ref = parse_record(payload)
    practice = actor.practice_id
    name = tokens.fingerprint("owner-record-key", [practice, actor.roster_id, opaque_id(key)])
    digest = tokens.fingerprint("owner-record-payload", payload)
    stored = frappe.db.get_value(OWNER_LINK, {"name": name, "practice": practice}, "*", as_dict=True, for_update=True)
    if stored:
        if not hmac.compare_digest(stored.intent_digest, digest):
            raise ApiFault(409, "idempotency_conflict")
        return _project(stored)

    context = frappe.db.get_value(
        "Registry Practice", practice, ["organization_party", "first_owner_link"], as_dict=True, for_update=True,
    )
    if not context or not context.organization_party or not frappe.db.exists(
        "Registry Party", {"name": context.organization_party, "practice": practice, "kind": "organization"},
    ):
        raise ApiFault(409, "action_held")
    if owner == context.organization_party:
        raise ApiFault(400, "invalid_request")
    if not frappe.db.get_value("Registry Party", {"name": owner, "practice": practice}, "name", for_update=True):
        raise ApiFault(404, "not_found")
    if frappe.db.get_value(OWNER_LINK, {"practice": practice, "owner_party": owner}, "name", for_update=True):
        raise ApiFault(409, "owner_link_exists")
    has_history = frappe.db.get_value(OWNER_LINK, {"practice": practice}, "name", for_update=True)
    first = not context.first_owner_link and not has_history
    recipients = _recipients(practice, for_update=True)
    # Both the link and every recipient's notice are part of the audited commit.
    audit_id = audit.record_event(
        actor, action="record_owner_link", request_id=request_id, subjects=[name, context.organization_party, owner],
        reason_code="first_owner_record" if first else "owner_recorded",
        after={"effective_on": day, "source_ref": source_ref, "first_record": first,
               "notice_recipients": list(recipients)},
    )
    row = frappe.get_doc({
        "doctype": OWNER_LINK, "practice": practice, "organization_party": context.organization_party,
        "owner_party": owner, "effective_on": day, "source_ref": source_ref, "recorded_actor": actor.roster_id,
        "recorded_role": actor.role, "first_record": int(first), "intent_digest": digest, "audit_event": audit_id,
    }).insert(ignore_permissions=True, set_name=name)
    if first:
        frappe.db.set_value("Registry Practice", practice, "first_owner_link", name)
    for recipient in recipients:
        frappe.get_doc({
            "doctype": NOTICE, "practice": practice, "owner_link": name, "recipient_roster": recipient,
            "event_kind": "owner_link_recorded", "effective_on": day,
        }).insert(ignore_permissions=True, set_name=tokens.fingerprint("owner-role-notice", [name, recipient]))
    return _project(row)


def _page(doctype, filters, *, after, fields):
    import frappe

    if after is not None:
        filters["name"] = [">", opaque_id(after)]
    rows = frappe.get_all(doctype, filters=filters, fields=fields, order_by="name asc", limit_page_length=PAGE_SIZE + 1)
    return rows[:PAGE_SIZE], rows[PAGE_SIZE - 1].name if len(rows) > PAGE_SIZE else None


def list_links(actor, *, after, request_id):
    from . import audit

    rows, cursor = _page(OWNER_LINK, {"practice": actor.practice_id}, after=after,
                         fields=["name", "organization_party", "owner_party", "effective_on", "recorded_role",
                                 "source_ref", "first_record", "audit_event"])
    audit.record_event(actor, action="read_owner_links", request_id=request_id,
                       subjects=[row.name for row in rows])
    return {"items": [_project(row) for row in rows], "next_cursor": cursor}


def list_notices(actor, *, after, request_id):
    from . import audit

    rows, cursor = _page(NOTICE, {"practice": actor.practice_id, "recipient_roster": actor.roster_id},
                         after=after, fields=["name", "owner_link", "event_kind", "effective_on"])
    audit.record_event(actor, action="read_owner_link_notices", request_id=request_id,
                       subjects=[row.name for row in rows])
    return {
        "items": [{"notice_id": row.name, "owner_link_id": row.owner_link,
                   "event": row.event_kind, "effective_on": str(row.effective_on)} for row in rows],
        "next_cursor": cursor,
    }
