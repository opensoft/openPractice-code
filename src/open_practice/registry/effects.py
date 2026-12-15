"""Persist local registry peer effects with the named decision that caused them."""

from dataclasses import asdict

import frappe

from . import audit, charge_reconciliation, privacy, reviews
from .dependencies import ehr_targets_conflict, retirement_evidence
from .fact_commands import practice_calendar_day


DUPLICATE_WORK = "Registry Duplicate Work"
INTENT = "Registry Boundary Intent"
SNAPSHOT_REFRESH = "ehr_snapshot_refresh"


def record_duplicate_work(actor, patient_roles, code, *, tokens, request_id, owner=None, evidence=None):
    if code == "relationship_review":
        kind = code
    else:
        kind = "ehr_identity_conflict" if code == "ehr_identity_conflict" else "retirement_hold"
    duplicate, staying = patient_roles
    # The EHR conflict belongs to the pair, whichever patient was selected for retirement.
    targets = sorted((duplicate, staying)) if kind == "ehr_identity_conflict" else [duplicate, staying]
    if kind == "relationship_review":
        # Proposals share open work under the practice lock. Never revive a
        # resolved ID, which would also revive every earlier comparison.
        name = frappe.db.get_value(DUPLICATE_WORK, {
            "practice": actor.practice_id, "kind": kind, "state": "open",
            "duplicate_patient": duplicate, "staying_patient": staying,
        }, "name", for_update=True)
        create = not name
        if create:
            name = tokens.fingerprint("duplicate-work", [actor.practice_id, kind, targets, request_id])
    else:
        name = tokens.fingerprint("duplicate-work", [actor.practice_id, kind, code, targets])
        create = not frappe.db.get_value(DUPLICATE_WORK, name, "name", for_update=True)
    if create:
        frappe.get_doc({
            "doctype": DUPLICATE_WORK, "practice": actor.practice_id, "duplicate_patient": duplicate,
            "staying_patient": staying, "kind": kind, "reason_code": code,
            "owner_roster": owner or actor.roster_id, "state": "open", "due_at": reviews.review_due(),
        }).insert(ignore_permissions=True, set_name=name)
        audit.record_held_work(actor, [(DUPLICATE_WORK, name)], request_id=request_id)
    audit.record_event(
        actor, action="record_duplicate_work", request_id=request_id, subjects=[name, duplicate, staying],
        reason_code=code,
        after={"kind": kind, "review_categories": ["coverages", "guarantor_assignment", "preferences"]}
        if kind == "relationship_review" else ({"source_evidence": evidence} if evidence is not None else None),
    )
    return name


def _patient_parties(practice, parties):
    if not parties:
        return {}
    return dict(frappe.db.get_values(
        "Registry Patient Role", {"practice": practice, "party": ["in", sorted(parties)]},
        ["name", "party"], order_by="name asc", for_update=True,
    ))


def _snapshot_flags(practice, roles, evidence, day):
    return {
        patient: privacy.export_restriction_codes(practice, party, "patient", day)
        for patient, party in roles.items()
        if evidence[patient] is not None and evidence[patient].ehr_state == "active" and evidence[patient].ehr_target
    }


def _source_evidence(practice, roles):
    now = reviews.work_now()
    return {patient: retirement_evidence(practice, patient, now) for patient in roles}


def _queue_snapshot(actor, patient, flags, source_event, *, tokens, request_id):
    practice = actor.practice_id
    intent = tokens.fingerprint("boundary-intent", [practice, SNAPSHOT_REFRESH, patient, source_event])
    event = audit.record_event(
        actor, action="queue_ehr_snapshot_refresh", request_id=request_id, subjects=[intent, patient, source_event],
        after={"contract": "openpractice-registry-effects/1.0", "intent": SNAPSHOT_REFRESH, "restriction_codes": flags},
    )
    frappe.get_doc({
        "doctype": INTENT, "practice": practice, "patient": patient, "kind": SNAPSHOT_REFRESH,
        "source_event": source_event, "audit_event": event,
    }).insert(ignore_permissions=True, set_name=intent)
    audit.record_held_work(actor, [(INTENT, intent)], request_id=request_id)


def journal_target(practice, patient, office, tokens):
    """An unavailable target cannot grant retirement or establish a particular conflict."""
    from open_practice.ehr_contract import EhrRefusal
    from open_practice.ehr_wire import Refused
    from .ehr_staff import indexed_links

    if not frappe.conf.get("ehr_exchange"):
        return None
    try:
        links = indexed_links({"practice_id": practice, "patient_id": patient, "office_id": office})
    except (EhrRefusal, Refused):
        return None
    return conflict_target(practice, links, tokens)


def _target_reference(row, issuer, practice, tokens):
    # Older pending decisions lack the selected chart. Never infer it from current demographics.
    if row["state"] == "pending":
        target = (row.get("subject") or {}).get("ehr_patient") if row.get("mode") == "link_existing" else None
    else:
        target = row.get("target")
    if (not isinstance(target, dict) or target.get("issuer") != issuer or target.get("namespace") != "openchart"
            or not isinstance(target.get("value"), str) or not target["value"].strip()):
        return None
    return tokens.fingerprint("ehr-conflict-target", [practice, issuer, target["namespace"], target["value"]])


def conflict_target(practice, links, tokens):
    """Multiple decisions prove a target only if every current selection identifies the same chart."""
    if not links:
        return None
    journal, rows = links
    states = ("active", "pending", "identity_review", "comparison_required")
    current = [row for row in rows if row["state"] in states]
    references = {_target_reference(row, journal.route.ehr_issuer, practice, tokens) for row in current}
    if len(references) != 1 or None in references:
        return None
    state = min((row["state"] for row in current), key=states.index)
    return {"state": state, "reference": references.pop()}


def distinct_targets(left, right):
    return left is not None and right is not None and left["reference"] != right["reference"]


def _record_conflicts(actor, left_roles, right_roles, evidence, native, tokens, request_id):
    for left in left_roles:
        for right in right_roles:
            pair = sorted((left, right))
            if distinct_targets(native.get(left), native.get(right)):
                proof = [{"journal_targets": [native[patient] for patient in pair]}]
            elif ehr_targets_conflict(evidence[left], evidence[right]):
                proof = [asdict(evidence[patient]) for patient in pair]
            else:
                continue
            record_duplicate_work(
                actor, pair, "ehr_identity_conflict", tokens=tokens, request_id=request_id, evidence=proof,
            )


def record_link_effects(actor, first, second, source_event, *, tokens, request_id, targets):
    practice = actor.practice_id
    roles = _patient_parties(practice, first | second)
    evidence = _source_evidence(practice, roles)
    if first.isdisjoint(second):
        left_roles = [patient for patient, party in roles.items() if party in first]
        right_roles = [patient for patient, party in roles.items() if party in second]
        _record_conflicts(actor, left_roles, right_roles, evidence, targets, tokens, request_id)
        charge_reconciliation.record_link_charges(actor, left_roles, right_roles, tokens=tokens, request_id=request_id)
    for patient, flags in _snapshot_flags(practice, roles, evidence, practice_calendar_day(practice)).items():
        _queue_snapshot(actor, patient, flags, source_event, tokens=tokens, request_id=request_id)


def snapshot_flags(practice, parties, day):
    roles = _patient_parties(practice, parties)
    return _snapshot_flags(practice, roles, _source_evidence(practice, roles), day)


def record_split_refreshes(actor, before, after, source_event, *, tokens, request_id):
    for patient, flags in after.items():
        if patient in before and before[patient] != flags:
            _queue_snapshot(actor, patient, flags, source_event, tokens=tokens, request_id=request_id)
