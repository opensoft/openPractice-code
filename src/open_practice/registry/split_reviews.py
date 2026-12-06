"""Work and protections created when a signed edge ending separates a component."""

from uuid import uuid4

import frappe
from frappe.utils import get_system_timezone

from . import audit, owner_links, privacy, reviews, same_person
from .fact_commands import calendar_date
from .frappe_context import authorize_request
from .transport import ApiFault, closed_fields, opaque_id


CAPABILITY = "patient.identity.link"
REVIEW = "Registry Split Review"


def _review_owner(actor, parties):
    roster = reviews.authority_roster(actor.practice_id, None, may_act=lambda grant: grant.capability == CAPABILITY)
    conflicts = parties | same_person.protected_members(actor.practice_id, actor.party_id)
    for candidate in roster:
        if candidate.kind != "human" or not candidate.act_role or not candidate.party_id:
            continue
        if conflicts.isdisjoint(same_person.protected_members(actor.practice_id, candidate.party_id)):
            return candidate.roster_id
    return actor.roster_id


def _affected_registry_work(practice, parties):
    zone = frappe.db.get_value("Registry Practice", practice, "time_zone", for_update=True)
    day = calendar_date(zone or get_system_timezone())
    restrictions = {}
    for party in sorted(parties):
        instructions, _ = privacy.project(practice, party, day)
        if instructions:
            restrictions[party] = [row["version_id"] for row in instructions]
    contacts = frappe.get_all(
        privacy.HOLD, filters={"practice": practice, "recipient_party": ["in", sorted(parties)]},
        pluck="name", order_by="name asc",
    )
    roles = frappe.get_all(
        "Registry Patient Role Hold", filters={"practice": practice, "party": ["in", sorted(parties)], "state": "open"},
        pluck="name", order_by="name asc",
    )
    return {"instruction_versions": restrictions, "contact_reviews": contacts, "role_holds": roles}


def record_ending(actor, edge, review_id, event_id, reason, *, request_id):
    """End one edge and commit all newly separated protections with it."""
    practice = actor.practice_id
    ended_at = reviews.work_now()
    revision = uuid4().hex
    frappe.db.set_value(same_person.EDGE, edge.name, {
        "ended_at": ended_at, "revision": revision, "end_reason": reason,
        "end_signer": actor.roster_id, "end_event": event_id,
    })
    first = same_person.members(practice, edge.party_a)
    second = same_person.members(practice, edge.party_b)
    pairs = same_person.separated_pairs(first, second)
    if not pairs:
        return revision, None

    item = frappe.get_doc({
        "doctype": REVIEW, "practice": practice, "edge": edge.name, "ending_review": review_id,
        "owner_roster": _review_owner(actor, first | second), "due_at": reviews.review_due(),
        "state": "pending", "pair_count": len(pairs),
    }).insert(ignore_permissions=True, set_name=uuid4().hex)
    for party_a, party_b in pairs:
        frappe.get_doc({
            "doctype": same_person.PAIR_PROTECTION, "practice": practice, "split_review": item.name,
            "party_a": party_a, "party_b": party_b, "state": "open",
        }).insert(ignore_permissions=True, set_name=uuid4().hex)
    # Keep the split's affected scopes in the protected record. A reviewer
    # resolves each current effect, including holds added after the ending.
    audit.record_event(
        actor, action="open_split_scope_review", request_id=request_id,
        subjects=[item.name, edge.name, review_id],
        after={"pairs": pairs, "due_at": reviews.format_due_at(item.due_at), "owner_roster": item.owner_roster,
               "affected_registry_work": _affected_registry_work(practice, first | second)},
    )
    return revision, item.name


def reader(practice, *, for_update=False):
    try:
        return owner_links.manager(practice, for_update=for_update), True
    except (frappe.PermissionError, ApiFault):
        return authorize_request(practice_id=practice, capability=CAPABILITY, for_update=for_update), False


def list_reviews(payload, practice, request_id):
    closed_fields(payload, {"practice_id"}, {"after"})
    actor, manager = reader(practice, for_update=True)
    filters = {"practice": practice, "state": "pending"}
    if "after" in payload:
        filters["name"] = [">", opaque_id(payload["after"])]
    now = reviews.work_now()
    visible = {"owner_roster": actor.roster_id}
    if manager:
        visible["due_at"] = ["<", now]
    rows = frappe.get_all(
        REVIEW, filters=filters, or_filters=visible,
        fields=["name", "state", "due_at", "owner_roster", "pair_count"], order_by="name asc", limit_page_length=26,
    )
    items = [{
        "review_id": row.name, "status": row.state, "owner_roster": row.owner_roster,
        "due_at": reviews.format_due_at(row.due_at), "past_due": row.due_at < now, "pair_count": row.pair_count,
    } for row in rows[:25]]
    audit.record_event(actor, action="read_split_scope_queue", request_id=request_id,
                       subjects=[item["review_id"] for item in items])
    return {"items": items, "next_cursor": rows[24].name if len(rows) > 25 else None}
