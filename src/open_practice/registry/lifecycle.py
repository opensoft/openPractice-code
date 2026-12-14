"""Dated patient-role changes and activity checks under the practice lock."""

from datetime import timezone
import hmac
from uuid import uuid4

import frappe

from . import audit, coverage, gateway_handoff, guarantors, lifecycle_dates, owner_links, patients, reviews, same_person
from .dependencies import EVIDENCE, retirement_evidence
from .fact_commands import parse_read_date, practice_calendar_day
from .transport import ApiFault, closed_fields, opaque_id


CAPABILITY = "patient.lifecycle"
EVENT = "Registry Lifecycle Event"
WORK = "Registry Role Review Work"
PATIENT = "Registry Patient Role"
DEACTIVATE = "deactivate_patient"
REACTIVATE = "reactivate_patient"
REASONS = {"no_longer_a_patient", "deceased", "other"}
REACTIVATION_REASONS = {"recorded_in_error", "resumed_care", "other"}
STATE_FIELDS = ["active", "deactivated_on", "deactivation_reason", "reactivated_on", "revision_token"]


def allows_activity(practice, patient, day, *, office=None):
    filters = {"practice": practice, "name": patient}
    if office is not None:
        filters["office"] = office
    role = frappe.db.get_value(PATIENT, filters, ["active", "deactivated_on"], as_dict=True, for_update=True)
    if not role:
        raise patients.PatientNotFound("Patient role unavailable.")
    periods = patients.closed_lifecycle_periods(practice, patient) if role.deactivated_on else ()
    return lifecycle_dates.allows_activity(
        day, active=role.active, deactivated_on=role.deactivated_on, closed_periods=periods,
    )


def parse_command(payload, operation):
    fields = {"patient_id", "expected_revision", "effective_on"}
    if operation == DEACTIVATE:
        fields.add("reason_code")
    elif operation != REACTIVATE:
        raise ApiFault(400, "invalid_request")
    closed_fields(payload, fields, {"reason_code"} - fields)
    reason = payload.get("reason_code")
    reasons = REASONS if operation == DEACTIVATE else REACTIVATION_REASONS
    if "reason_code" in payload and (not isinstance(reason, str) or reason not in reasons):
        raise ApiFault(400, "invalid_request")
    return {
        "operation": operation,
        "patient_id": opaque_id(payload["patient_id"]),
        "expected_revision": opaque_id(payload["expected_revision"]),
        "effective_on": parse_read_date({"as_of": payload["effective_on"]}),
        **({"reason_code": reason} if reason else {}),
    }


def current_state(patient, command):
    prior = frappe.db.get_value(PATIENT, {"practice": patient["practice_id"], "name": patient["patient_id"]},
                               STATE_FIELDS, as_dict=True, for_update=True)
    if prior.revision_token != command["expected_revision"]:
        raise ApiFault(409, "stale_revision")
    when = command["effective_on"]
    if when < patient["birth_date"]:
        raise ApiFault(400, "invalid_request")
    if command["operation"] == DEACTIVATE:
        if not prior.active or (prior.reactivated_on and when < str(prior.reactivated_on)):
            raise ApiFault(409, "action_held")
    elif (prior.active or prior.deactivation_reason == "duplicate" or not prior.deactivated_on
          or when < str(prior.deactivated_on)):
        raise ApiFault(409, "action_held")
    return prior


def affected_parties(patient, day):
    """Subject roles for own-record checks, including effective related parties."""
    parties = {patient["party_id"]}
    assignment = guarantors.effective(patient, guarantors.timeline(patient), day)
    parties.add(assignment["party_id"])
    parties.update(row["values"]["subscriber_party_id"] for row in coverage.project(patient, as_of=day))
    return {member for party in parties for member in same_person.protected_members(patient["practice_id"], party)}


def _other_roles(patient, effective_on):
    practice, party, patient_id = (patient[key] for key in ("practice_id", "party_id", "patient_id"))
    current = " AND ".join(guarantors.CURRENT_ASSIGNMENT_FILTERS)
    for (assignment,) in frappe.db.sql(
        f"""SELECT assignment.name FROM `tabRegistry Guarantor Assignment` AS assignment
              WHERE assignment.practice = %s AND assignment.guarantor_party = %s
                AND assignment.relationship != 'self' AND {current}""",
        (practice, party, effective_on, effective_on, effective_on),
    ):
        yield "guarantor", assignment
    subscribers = frappe.db.sql(
        """SELECT DISTINCT patient FROM `tabRegistry Coverage Version`
            WHERE practice = %s AND patient != %s
              AND JSON_UNQUOTE(JSON_EXTRACT(values_json, '$.subscriber_party_id')) = %s""",
        (practice, patient_id, party),
    )
    for (role,) in subscribers:
        subscriber_roles = coverage.project({"practice_id": practice, "patient_id": role}, as_of=effective_on)
        for fact in subscriber_roles:
            if fact["values"]["subscriber_party_id"] == party:
                yield "subscriber", fact["fact_id"]
    for (binding,) in frappe.db.get_values(
        "Registry Roster Binding", {"practice": practice, "party_id": party, "actor_kind": "human", "active": 1},
        "name", for_update=True,
    ):
        yield "staff", binding
    for row in owner_links._party_links(practice, party):
        ending = owner_links._ending(practice, row.name)
        change = owner_links._latest_change(practice, row.name)
        if owner_links._effective_on(row, change) <= effective_on and (
            not ending or effective_on < str(ending.first_inactive_on)
        ):
            yield "owner", row.name
    for side in ("party_a", "party_b"):
        for (edge,) in frappe.db.get_values(
            same_person.EDGE, {"practice": practice, side: party, "ended_at": ["is", "not set"]},
            "name", for_update=True,
        ):
            yield "same_person_link", edge
    now = reviews.work_now()
    peer = retirement_evidence(practice, patient_id, now)
    if peer and peer.ehr_state in {"pending", "active"}:
        evidence = frappe.db.get_value(EVIDENCE, {"practice": practice, "patient": patient_id}, "name", for_update=True)
        yield "ehr_link", evidence
    gateway = gateway_handoff._read_evidence(practice, patient_id, now.replace(tzinfo=timezone.utc))
    if gateway and gateway.link.state in {"pending", "active"}:
        evidence = frappe.db.get_value(EVIDENCE, {"practice": practice, "patient": patient_id}, "name", for_update=True)
        yield "gateway_link", evidence


def _create_role_work(actor, patient, name, day, *, tokens, request_id):
    work_ids = []
    roles = set(_other_roles(patient, day))
    today = practice_calendar_day(actor.practice_id)
    if today != day:
        roles.update(_other_roles(patient, today))
    for kind, reference in sorted(roles):
        work_id = tokens.fingerprint("death-role-review", [name, kind, reference])
        frappe.get_doc({
            "doctype": WORK, "practice": actor.practice_id, "office": patient["office_id"],
            "patient": patient["patient_id"], "source_event": name, "role_kind": kind, "role_ref": reference,
            "owner_roster": actor.roster_id, "state": "open", "due_at": reviews.review_due(),
        }).insert(ignore_permissions=True, set_name=work_id)
        audit.record_event(
            actor, action="open_death_role_review", request_id=request_id,
            subjects=[name, patient["patient_id"], work_id], reason_code="deceased",
            after={"role_kind": kind, "role_ref": reference, "owner_roster": actor.roster_id},
        )
        work_ids.append(work_id)
    if work_ids:
        audit.record_held_work(actor, [(WORK, work_id) for work_id in work_ids], request_id=request_id)
    return work_ids


def history(patient):
    rows = frappe.db.get_values(
        EVENT, {"practice": patient["practice_id"], "patient": patient["patient_id"]},
        ["name", "operation", "effective_on", "prior_cutoff", "reason_code", "audit_ref"],
        as_dict=True, order_by=None, for_update=True,
    )
    return [
        {"event_id": row.name, "operation": row.operation,
         "effective_on": str(row.effective_on), "reason_code": row.reason_code or None,
         **({"prior_cutoff": str(row.prior_cutoff)} if row.prior_cutoff else {})}
        for row in audit.lifecycle_in_order(patient["practice_id"], patient["patient_id"], rows)
    ]


def list_role_work(actor, office, *, after, request_id):
    filters = {"practice": actor.practice_id, "office": office, "owner_roster": actor.roster_id, "state": "open"}
    if after is not None:
        filters["name"] = [">", opaque_id(after)]
    rows = frappe.get_all(WORK, filters=filters, fields=["name", "patient", "role_kind", "due_at"],
                          order_by="name asc", limit_page_length=26)
    items = [
        {"work_id": row.name, "patient_id": row.patient, "role_kind": row.role_kind,
         "status": "open", "due_at": reviews.format_due_at(row.due_at), "past_due": reviews.work_now() > row.due_at}
        for row in rows[:25]
    ]
    audit.record_event(actor, action="list_death_reviews", request_id=request_id,
                       subjects=[item["work_id"] for item in items])
    return {"items": items, "next_cursor": rows[24].name if len(rows) > 25 else None}


def execute(patient, actor, command, *, tokens, key, request_id, review_id=None):
    practice, patient_id, party = (patient[field] for field in ("practice_id", "patient_id", "party_id"))
    operation, day = command["operation"], command["effective_on"]
    name = tokens.fingerprint("patient-lifecycle-key", [practice, actor.roster_id, operation, opaque_id(key)])
    digest = tokens.fingerprint("patient-lifecycle-intent", [command, review_id])
    subjects = [name, patient_id, party] + ([review_id] if review_id else [])
    saved = frappe.db.get_value(EVENT, {"practice": practice, "name": name},
                                ["patient", "intent_digest", "audit_ref"], as_dict=True, for_update=True)
    if saved:
        if saved.patient != patient_id or not hmac.compare_digest(saved.intent_digest, digest):
            raise ApiFault(409, "idempotency_conflict")
        receipt = audit.read_event_after(practice, saved.audit_ref, action=operation, subjects=subjects)["receipt"]
        audit.record_event(actor, action="replay_patient_lifecycle", request_id=request_id, subjects=subjects)
        return receipt

    if review_id is None and (actor.party_id in affected_parties(patient, day)
                              or actor.party_id in affected_parties(patient, practice_calendar_day(practice))):
        raise ApiFault(409, "action_held")
    prior = current_state(patient, command)
    prior_cutoff = str(prior.deactivated_on) if operation == REACTIVATE else None
    reason = command.get("reason_code")
    changes = {"active": 1, "reactivated_on": day} if operation == REACTIVATE else {
        "active": 0, "deactivated_on": day, "deactivation_reason": reason, "reactivated_on": None,
    }
    changes["revision_token"] = uuid4().hex
    from .ehr_staff import publishing
    with publishing(patient, actor):
        frappe.db.set_value(PATIENT, patient_id, changes)
        projection = patients.get_patient(practice, patient_id)
    work_ids = _create_role_work(actor, patient, name, day, tokens=tokens, request_id=request_id) if (
        operation == DEACTIVATE and reason == "deceased"
    ) else []
    receipt = {
        "patient_id": patient_id, "effective_on": day, "revision": changes["revision_token"],
        "active": projection["active"], "review_work_ids": work_ids,
    }
    if operation == DEACTIVATE:
        receipt.update(deactivated_on=day, deactivation_reason=reason)
    before = {field: str(value) if field.endswith("_on") and value else value for field, value in prior.items()}
    event = audit.record_event(actor, action=operation, request_id=request_id, subjects=subjects, before=before,
                               after={"changes": changes, "receipt": receipt}, reason_code=reason,
                               value_owner=patient_id)
    frappe.get_doc({
        "doctype": EVENT, "practice": practice, "patient": patient_id, "operation": operation,
        "effective_on": day, "prior_cutoff": prior_cutoff, "reason_code": reason,
        "intent_digest": digest, "audit_ref": event,
    }).insert(ignore_permissions=True, set_name=name)
    return receipt
