"""Prepare nonclinical owner-correction notices and undelivered work."""

import frappe

from . import audit, owner_links, privacy, reviews
from .fact_commands import calendar_date


WORK = "Registry Owner Notice Work"


def practice_day(practice):
    from frappe.utils import get_system_timezone

    zone = frappe.db.get_value("Registry Practice", practice, "time_zone", for_update=True)
    return calendar_date(zone or get_system_timezone())


def prepare(actor, owner, review_id, *, tokens, request_id):
    practice = actor.practice_id
    today = practice_day(practice)
    recipients = owner_links.active_owners(practice, today) | {owner.owner_party}
    work = []
    for party in sorted(recipients):
        name = tokens.fingerprint("owner-correction-notice", [review_id, party])
        channel, destination = privacy.owner_notice_destination(practice, party, today)
        status = "ready_for_delivery" if destination else "open"
        payload = {"template": "owner_link_corrected", "status": status}
        if destination:
            payload.update(channel=channel, destination=destination)
        event = audit.record_event(
            actor, action="prepare_owner_ending_notice", request_id=request_id,
            subjects=[name, party, review_id], after=payload,
        )
        frappe.get_doc({
            "doctype": WORK, "practice": practice, "review": review_id, "recipient_party": party,
            "owner_roster": actor.roster_id, "status": status, "notice_event": event, "due_at": reviews.review_due(),
        }).insert(ignore_permissions=True, set_name=name)
        work.append((WORK, name))
    audit.record_held_work(actor, work, request_id=request_id)


def summary(work):
    return {"work_id": work.name, "review_id": work.review, "status": work.status, "owner_roster": work.owner_roster}


def list_work(actor, *, after, request_id):
    filters = {"practice": actor.practice_id, "status": ["in", ["open", "delivery_pending", "delivery_indeterminate"]]}
    if actor.role != reviews.ACCOUNTANT_ROLE:
        filters["owner_roster"] = actor.roster_id
    rows, cursor = owner_links.page(WORK, filters, after=after,
                                    fields=["name", "review", "owner_roster", "status"])
    audit.record_event(actor, action="list_owner_notice_work", request_id=request_id,
                       subjects=[row.name for row in rows])
    return {"items": [summary(row) for row in rows], "next_cursor": cursor}
