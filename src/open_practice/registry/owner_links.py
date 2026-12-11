"""Factual practice ownership and its practice-local notifications."""

from datetime import date, timedelta
import hmac

from . import same_person
from .context import RegistryActor
from .fact_commands import parse_read_date
from .transport import ApiFault, closed_fields, opaque_id


CAPABILITY = "practice.owner.update"
MANAGER_ROLE = "practice_manager"
OWNER_LINK = "Registry Owner Link"
ENDING = "Registry Owner Link Ending"
CHANGE = "Registry Owner Link Change"
NOTICE = "Registry Owner Link Notice"
NOTICE_ROLES = (MANAGER_ROLE, "controller_or_office_manager", "outside_accountant")
PAGE_SIZE = 25


def parse_record(payload):
    closed_fields(payload, {"practice_id", "action", "owner_party_id", "effective_on", "source_ref"})
    if payload["action"] != "record":
        raise ApiFault(400, "invalid_request")
    return opaque_id(payload["owner_party_id"]), parse_read_date({"as_of": payload["effective_on"]}), opaque_id(payload["source_ref"])


def parse_end(payload, *, reviewed=False):
    fields = {"practice_id", "action", "owner_link_id", "expected_revision", "effective_on", "reason_code", "source_ref"}
    if reviewed and payload.get("reason_code") == "recorded_in_error":
        fields.add("mistake_description")
    closed_fields(payload, fields)
    if payload["action"] != "end":
        raise ApiFault(400, "invalid_request")
    reason = payload["reason_code"]
    if reason == "recorded_in_error" and not reviewed:
        raise ApiFault(409, "action_held")
    if reason not in ("ownership_ended", "deceased", "recorded_in_error"):
        raise ApiFault(400, "invalid_request")
    return (
        opaque_id(payload["owner_link_id"]), opaque_id(payload["expected_revision"]),
        parse_read_date({"as_of": payload["effective_on"]}), reason, opaque_id(payload["source_ref"]),
    )


def parse_change(payload):
    closed_fields(payload, {"practice_id", "action", "owner_link_id", "expected_revision", "effective_on", "source_ref"})
    if payload["action"] != "change":
        raise ApiFault(400, "invalid_request")
    return (
        opaque_id(payload["owner_link_id"]), opaque_id(payload["expected_revision"]),
        parse_read_date({"as_of": payload["effective_on"]}), opaque_id(payload["source_ref"]),
    )


def manager(practice, *, for_update=False):
    from .frappe_context import authorize_request

    actor = authorize_request(practice_id=practice, capability=CAPABILITY, for_update=for_update)
    if actor.role != MANAGER_ROLE:
        raise ApiFault(403, "permission_denied")
    return actor


def _recipients(practice, *, user=None, for_update=False):
    import frappe

    filters = {"practice": practice, "active": 1}
    if user is not None:
        filters["user"] = user
    bindings = frappe.db.get_values(
        "Registry Roster Binding", filters,
        ["name", "user", "party_id", "actor_kind"], as_dict=True, order_by="name asc", for_update=for_update,
    )
    counts = {}
    for row in bindings:
        key = row.user.casefold()
        counts[key] = counts.get(key, 0) + 1
    # A second binding of any kind makes the login ambiguous.
    candidates = {
        row.name: row for row in bindings
        if counts[row.user.casefold()] == 1 and row.actor_kind == "human" and row.party_id
        and (user is None or user == row.user)
    }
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


def _revision(owner, change, ending):
    if ending and (not change or change.ending != ending.name):
        return ending.name
    return change.name if change else owner.name


def _effective_on(owner, change):
    return str(change.effective_on if change else owner.effective_on)


def _project(row, ending=None, change=None):
    result = {
        "owner_link_id": row.name, "revision": row.name, "organization_party_id": row.organization_party,
        "owner_party_id": row.owner_party, "effective_on": str(row.effective_on),
        "source_ref": row.source_ref, "recorded_role": row.recorded_role,
        "first_record": bool(row.first_record), "audit_event_id": row.audit_event,
        "effective_through": None,
    }
    if change:
        result.update(effective_on=str(change.effective_on), source_ref=change.source_ref,
                      change_audit_event_id=change.audit_event)
    if ending:
        last_day = date.fromisoformat(str(ending.first_inactive_on)) - timedelta(days=1)
        result.update(effective_through=last_day.isoformat(), end_reason=ending.reason_code,
                      ending_audit_event_id=ending.audit_event)
    result["revision"] = _revision(row, change, ending)
    return result


def _notify(practice, name, event, day, recipients, *, tokens, revision=None):
    import frappe

    for recipient in recipients:
        key = [name, recipient, event]
        if revision:
            key.append(revision)
        frappe.get_doc({
            "doctype": NOTICE, "practice": practice, "owner_link": name, "recipient_roster": recipient,
            "event_kind": event, "effective_on": day,
        }).insert(ignore_permissions=True, set_name=tokens.fingerprint("owner-role-notice", key))


def _ending(practice, owner_link_id):
    import frappe

    return frappe.db.get_value(
        ENDING, {"practice": practice, "owner_link": owner_link_id},
        ["name", "first_inactive_on", "reason_code", "audit_event", "prior_change"], as_dict=True, for_update=True,
    )


def _latest_change(practice, owner_link_id):
    import frappe

    return frappe.db.get_value(
        CHANGE, {"practice": practice, "owner_link": owner_link_id}, "*",
        as_dict=True, order_by="sequence desc", for_update=True,
    )


def _party_links(practice, owner_party):
    import frappe

    return frappe.db.get_values(
        OWNER_LINK, {"practice": practice, "owner_party": owner_party}, ["name", "effective_on"],
        as_dict=True, order_by="name asc", for_update=True,
    )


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
    for prior in _party_links(practice, owner):
        ending = _ending(practice, prior.name)
        if not ending or str(ending.first_inactive_on) > day:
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
    _notify(practice, name, "owner_link_recorded", day, recipients, tokens=tokens)
    return _project(row)


def end(actor, payload, *, key, tokens, request_id):
    """Append an ordinary third-party ending."""
    import frappe

    link_id, expected, day, reason, source_ref = parse_end(payload)
    practice = actor.practice_id
    name = tokens.fingerprint("owner-ending-key", [practice, actor.roster_id, opaque_id(key)])
    digest = tokens.fingerprint("owner-ending-payload", payload)
    owner = load_link(practice, link_id)
    if owner.owner_party in same_person.protected_members(practice, actor.party_id):
        raise ApiFault(409, "action_held")
    duplicate = frappe.db.get_value(ENDING, {"name": name, "practice": practice}, "*", as_dict=True, for_update=True)
    if duplicate:
        if not hmac.compare_digest(duplicate.intent_digest, digest):
            raise ApiFault(409, "idempotency_conflict")
        return _project(owner, duplicate, _change_version(practice, link_id, duplicate.prior_change))
    latest, _ = check_revision(owner, expected, day)
    return append_ending(
        actor, owner, name, day, reason, source_ref, digest, latest=latest, tokens=tokens, request_id=request_id,
    )


def load_link(practice, link_id):
    import frappe

    owner = frappe.db.get_value(
        OWNER_LINK, {"name": link_id, "practice": practice}, "*", as_dict=True, for_update=True,
    )
    if not owner:
        raise ApiFault(404, "not_found")
    return owner


def active_owners(practice, day):
    import frappe

    records = frappe.db.get_values(
        OWNER_LINK, {"practice": practice}, ["name", "owner_party", "effective_on"],
        as_dict=True, order_by="name asc", for_update=True,
    )
    result = set()
    for row in records:
        change = _latest_change(practice, row.name)
        ending = _ending(practice, row.name)
        if _effective_on(row, change) <= day and (not ending or day < str(ending.first_inactive_on)):
            result.add(row.owner_party)
    return result


def check_revision(owner, expected, day, *, action="end"):
    practice, link_id = owner.practice, owner.name
    latest = _latest_change(practice, link_id)
    ending = _ending(practice, link_id)
    if expected != _revision(owner, latest, ending) or (ending and action == "end"):
        raise ApiFault(409, "stale_revision")
    current_start = _effective_on(owner, latest)
    if action == "end":
        if day <= current_start:
            raise ApiFault(400, "invalid_request")
    else:
        end = str(ending.first_inactive_on) if ending else None
        if day == current_start or (end and day >= end):
            raise ApiFault(400, "invalid_request")
        for prior in _party_links(practice, owner.owner_party):
            if prior.name == link_id:
                continue
            prior_end = _ending(practice, prior.name)
            prior_start = _effective_on(prior, _latest_change(practice, prior.name))
            if (not end or prior_start < end) and (not prior_end or day < str(prior_end.first_inactive_on)):
                raise ApiFault(409, "owner_link_exists")
    return latest, ending


def _change_version(practice, link_id, version):
    import frappe

    if not version:
        return None
    row = frappe.db.get_value(
        CHANGE, {"practice": practice, "owner_link": link_id, "name": version}, "*",
        as_dict=True, for_update=True,
    )
    if not row:
        raise ApiFault(503, "temporarily_unavailable")
    return row


def change(actor, payload, *, key, tokens, request_id):
    import frappe

    link_id, expected, day, source_ref = parse_change(payload)
    practice = actor.practice_id
    name = tokens.fingerprint("owner-change-key", [practice, actor.roster_id, opaque_id(key)])
    digest = tokens.fingerprint("owner-change-payload", payload)
    owner = load_link(practice, link_id)
    if owner.owner_party in same_person.protected_members(practice, actor.party_id):
        raise ApiFault(409, "action_held")
    duplicate = frappe.db.get_value(CHANGE, {"name": name, "practice": practice}, "*", as_dict=True, for_update=True)
    if duplicate:
        if not hmac.compare_digest(duplicate.intent_digest, digest):
            raise ApiFault(409, "idempotency_conflict")
        original_end = _ending(practice, link_id) if duplicate.ending else None
        if duplicate.ending and (not original_end or original_end.name != duplicate.ending):
            raise ApiFault(503, "temporarily_unavailable")
        return _project(owner, original_end, duplicate)
    latest, ending = check_revision(owner, expected, day, action="change")
    return append_change(
        actor, owner, name, day, source_ref, digest, latest=latest, ending=ending,
        tokens=tokens, request_id=request_id,
    )


def append_change(actor, owner, name, day, source_ref, digest, *, latest, ending, tokens, request_id, review=None):
    import frappe
    from . import audit

    practice, link_id = owner.practice, owner.name
    recipients = _recipients(practice, for_update=True)
    previous_revision = _revision(owner, latest, ending)
    subjects = [link_id, name, owner.organization_party, owner.owner_party]
    after = {"effective_on": day, "source_ref": source_ref, "notice_recipients": list(recipients)}
    if review:
        subjects.append(review)
        after["review_id"] = review
    audit_id = audit.record_event(
        actor, action="change_owner_link", request_id=request_id, subjects=subjects,
        before={"effective_on": _effective_on(owner, latest), "revision": previous_revision,
                "source_ref": latest.source_ref if latest else owner.source_ref},
        after=after,
    )
    version = frappe.get_doc({
        "doctype": CHANGE, "practice": practice, "owner_link": link_id, "previous_revision": previous_revision,
        "sequence": (latest.sequence if latest else 0) + 1, "ending": ending.name if ending else None,
        "effective_on": day, "source_ref": source_ref, "recorded_actor": actor.roster_id, "recorded_role": actor.role,
        "intent_digest": digest, "audit_event": audit_id, "review": review,
    }).insert(ignore_permissions=True, set_name=name)
    _notify(practice, link_id, "owner_link_changed", day, recipients, tokens=tokens, revision=version.name)
    return _project(owner, ending, version)


def append_ending(actor, owner, name, day, reason, source_ref, digest, *, latest, tokens, request_id, review=None):
    import frappe
    from . import audit

    practice, link_id = owner.practice, owner.name
    recipients = _recipients(practice, for_update=True)
    after = {"first_inactive_on": day, "source_ref": source_ref, "notice_recipients": list(recipients)}
    subjects = [link_id, name, owner.organization_party, owner.owner_party]
    if review:
        subjects.append(review)
        after["review_id"] = review
    audit_id = audit.record_event(
        actor, action="end_owner_link", request_id=request_id,
        subjects=subjects, reason_code=reason,
        before={"effective_on": _effective_on(owner, latest), "effective_through": None}, after=after,
    )
    version = frappe.get_doc({
        "doctype": ENDING, "practice": practice, "owner_link": link_id,
        "first_inactive_on": day, "reason_code": reason, "source_ref": source_ref,
        "recorded_actor": actor.roster_id, "recorded_role": actor.role,
        "intent_digest": digest, "audit_event": audit_id, "review": review,
        "prior_change": latest.name if latest else None,
    }).insert(ignore_permissions=True, set_name=name)
    _notify(practice, link_id, "owner_link_ended", day, recipients, tokens=tokens)
    return _project(owner, version, latest)


def page(doctype, filters, *, after, fields):
    import frappe

    if after is not None:
        filters["name"] = [">", opaque_id(after)]
    rows = frappe.get_all(doctype, filters=filters, fields=fields, order_by="name asc", limit_page_length=PAGE_SIZE + 1)
    return rows[:PAGE_SIZE], rows[PAGE_SIZE - 1].name if len(rows) > PAGE_SIZE else None


def list_links(actor, *, after, request_id):
    from . import audit

    rows, cursor = page(OWNER_LINK, {"practice": actor.practice_id}, after=after,
                         fields=["name", "organization_party", "owner_party", "effective_on", "recorded_role",
                                 "source_ref", "first_record", "audit_event"])
    audit.record_event(actor, action="read_owner_links", request_id=request_id,
                       subjects=[row.name for row in rows])
    actor_parties = same_person.protected_members(actor.practice_id, actor.party_id)
    return {
        "items": [
            {**_project(row, _ending(actor.practice_id, row.name), _latest_change(actor.practice_id, row.name)),
             "requires_own_review": row.owner_party in actor_parties}
            for row in rows
        ],
        "next_cursor": cursor,
    }


def list_changes(actor, link_id, *, after_sequence, request_id):
    import frappe
    from . import audit

    if type(after_sequence) is not int or not 0 <= after_sequence <= 2_147_483_647:
        raise ApiFault(400, "invalid_request")
    owner = load_link(actor.practice_id, opaque_id(link_id))
    rows = frappe.get_all(
        CHANGE, filters={"practice": actor.practice_id, "owner_link": owner.name, "sequence": [">", after_sequence]},
        fields=["name", "sequence", "previous_revision", "effective_on", "source_ref", "recorded_actor",
                "recorded_role", "review", "audit_event"],
        order_by="sequence asc", limit_page_length=PAGE_SIZE + 1,
    )
    visible = rows[:PAGE_SIZE]
    audit.record_event(actor, action="read_owner_link_changes", request_id=request_id,
                       subjects=[owner.name, owner.owner_party, *(row.name for row in visible)])
    return {
        "original": _project(owner),
        "items": [{"revision": row.name, "sequence": row.sequence, "previous_revision": row.previous_revision,
                   "effective_on": str(row.effective_on), "source_ref": row.source_ref,
                   "recorded_actor": row.recorded_actor, "recorded_role": row.recorded_role,
                   "review_id": row.review or None, "audit_event_id": row.audit_event} for row in visible],
        "next_cursor": visible[-1].sequence if len(rows) > PAGE_SIZE else None,
    }


def list_notices(actor, *, after, request_id):
    from . import audit

    rows, cursor = page(NOTICE, {"practice": actor.practice_id, "recipient_roster": actor.roster_id},
                         after=after, fields=["name", "owner_link", "event_kind", "effective_on"])
    audit.record_event(actor, action="read_owner_link_notices", request_id=request_id,
                       subjects=[row.name for row in rows])
    return {
        "items": [{"notice_id": row.name, "owner_link_id": row.owner_link,
                   "event": row.event_kind, "effective_on": str(row.effective_on)} for row in rows],
        "next_cursor": cursor,
    }
