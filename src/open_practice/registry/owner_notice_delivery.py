"""Dispatch an owner notice through the registry's trusted delivery port."""

from copy import deepcopy
from dataclasses import dataclass
from uuid import uuid4

import frappe

from . import audit, owner_notices, privacy
from .transport import ApiFault, opaque_id


TEMPLATE = "owner_link_corrected"
_RESULT_STATUS = {
    "delivered": "delivered",
    "undelivered": "open",
    "indeterminate": "delivery_indeterminate",
}
_PENDING = "delivery_pending"


@dataclass(frozen=True)
class NoticeDelivery:
    work_id: str
    attempt_id: str
    template: str
    channel: str
    destination: dict


@dataclass(frozen=True)
class DeliveryResult:
    outcome: str
    receipt_ref: str | None = None


def _load(practice, work_id, authenticate):
    if frappe.db.get_value(
        "Registry Practice", {"name": practice, "active": 1}, "name", for_update=True,
    ) != practice:
        raise ApiFault(403, "permission_denied")
    actor = authenticate()
    if actor.practice_id != practice or actor.office_id is not None or actor.role not in (
        "practice_manager", "controller_or_office_manager",
    ):
        raise ApiFault(403, "permission_denied")
    work = frappe.db.get_value(
        owner_notices.WORK, {"name": work_id, "practice": practice, "owner_roster": actor.roster_id},
        "*", as_dict=True, for_update=True,
    )
    if not work:
        raise ApiFault(404, "not_found")
    return actor, work


def _subjects(work):
    return [work.name, work.recipient_party, work.review]


def _result(provider, value):
    try:
        response = provider(value)
        if isinstance(response, DeliveryResult) and response.outcome in ("delivered", "undelivered", "indeterminate"):
            if response.receipt_ref:
                return DeliveryResult(response.outcome, opaque_id(response.receipt_ref))
    except Exception:
        # An exception does not prove that the transport avoided the side effect.
        pass
    return DeliveryResult("indeterminate")


def _finish(actor, work, status, outcome, details, request_id):
    event = audit.record_event(
        actor, action="finish_owner_notice_delivery", request_id=request_id, subjects=_subjects(work),
        reason_code=outcome, before={"status": work.status},
        after={"attempt_id": work.attempt_id, "status": status, **details},
    )
    frappe.db.set_value(owner_notices.WORK, work.name, {"status": status, "dispatch_event": event})
    audit.record_held_work(actor, [(owner_notices.WORK, work.name)], request_id=request_id)
    work.status = status
    audit.commit_and_anchor(work.practice)
    return owner_notices.summary(work)


def dispatch(practice, work_id, *, authenticate, deliver, request_id):
    """Run a standalone delivery for the assigned decider using a trusted transport.

    The first commit reserves exactly one attempt before the transport can act.
    A process that loses its outcome leaves a visible reservation. A future
    call may retry a definite non-delivery, but cannot retransmit the
    reservation or an acknowledged or indeterminate attempt.
    """
    try:
        actor, work = _load(opaque_id(practice), opaque_id(work_id), authenticate)
        if work.status not in ("open", "ready_for_delivery"):
            audit.commit_and_anchor(practice)
            return owner_notices.summary(work)

        prepared = audit.read_event_after(
            practice, work.notice_event, action="prepare_owner_ending_notice", subjects=_subjects(work),
        )
        if prepared.get("template") != TEMPLATE:
            raise audit.AuditUnavailable("Owner notice does not match its delivery contract.")
        channel, destination = privacy.owner_notice_destination(
            practice, work.recipient_party, owner_notices.practice_day(practice),
        )
        if not destination:
            return _finish(actor, work, "open", "no_permitted_destination", {}, request_id)
        attempt_id = uuid4().hex
        event = audit.record_event(
            actor, action="reserve_owner_notice_delivery", request_id=request_id, subjects=_subjects(work),
            before={"status": work.status},
            after={"attempt_id": attempt_id, "status": _PENDING, "channel": channel, "destination": destination},
        )
        frappe.db.set_value(owner_notices.WORK, work.name, {
            "attempt_id": attempt_id, "status": _PENDING, "dispatch_event": event,
        })
        audit.record_held_work(actor, [(owner_notices.WORK, work.name)], request_id=request_id)
        audit.commit_and_anchor(practice)

        # The reservation released the lock. Recheck the assignment and the
        # current destination under a new lock directly before the handoff.
        actor, work = _load(practice, work.name, authenticate)
        if work.status != _PENDING or work.attempt_id != attempt_id:
            raise ApiFault(409, "stale_revision")
        current_channel, current_destination = privacy.owner_notice_destination(
            practice, work.recipient_party, owner_notices.practice_day(practice),
        )
        if not current_destination:
            return _finish(actor, work, "open", "no_permitted_destination", {}, request_id)
        if (channel, destination) != (current_channel, current_destination):
            return _finish(actor, work, "open", "destination_changed", {}, request_id)
        delivery = NoticeDelivery(work.name, attempt_id, TEMPLATE, channel, deepcopy(destination))
        result = _result(deliver, delivery)
        return _finish(actor, work, _RESULT_STATUS[result.outcome], result.outcome,
                       {"channel": channel, "receipt_ref": result.receipt_ref}, request_id)
    except Exception:
        frappe.db.rollback()
        raise


def reconcile(practice, work_id, *, authenticate, lookup, request_id):
    """Resolve an uncertain attempt only through an authoritative receipt lookup."""
    try:
        actor, work = _load(opaque_id(practice), opaque_id(work_id), authenticate)
        if work.status not in (_PENDING, "delivery_indeterminate"):
            audit.commit_and_anchor(practice)
            return owner_notices.summary(work)
        evidence = audit.read_event_after(
            practice, work.dispatch_event,
            action="reserve_owner_notice_delivery" if work.status == _PENDING else "finish_owner_notice_delivery",
            subjects=_subjects(work),
        )
        if evidence.get("attempt_id") != work.attempt_id:
            raise audit.AuditUnavailable("Owner notice does not match its reserved attempt.")
        result = _result(lookup, work.attempt_id)
        if result.outcome == "indeterminate":
            audit.commit_and_anchor(practice)
            return owner_notices.summary(work)
        return _finish(actor, work, _RESULT_STATUS[result.outcome], result.outcome,
                       {"receipt_ref": result.receipt_ref, "receipt_source": "reconciliation"}, request_id)
    except Exception:
        frappe.db.rollback()
        raise
