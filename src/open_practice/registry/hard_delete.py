"""Named review and authoritative recheck of erroneous patient-role eligibility."""

from dataclasses import dataclass
from uuid import uuid4

import frappe

from open_practice import frappe_session_desk as desk
from open_practice.site import registry_binding_fingerprint

from . import audit, effects, hard_delete_policy, identity_reviews, lifecycle, receipts, removal_scope, reviews, same_person
from .authority import OwnReviewRoute, route_own_review
from .dependencies import EVIDENCE, has_link_history
from .fact_commands import practice_calendar_day
from .transport import ApiFault, closed_fields, opaque_id


KIND = "hard_delete"
CAPABILITY = "patient.identity.delete"
REASON = "recorded_in_error"
POSITIVE_EVIDENCE = {
    "future_appointment": "appointment", "uncharged_visit": "thread", "unbilled_charge": "charge",
    "claim_in_flight": "claim", "open_balance": "balance",
}


@dataclass(frozen=True)
class EligibilityHold:
    code: str


@dataclass(frozen=True)
class ConfirmedRemoval:
    route: OwnReviewRoute
    plan: dict


def _exists(doctype, **filters):
    return bool(frappe.db.get_value(doctype, filters, "name", for_update=True))


def _exists_on_side(doctype, fields, value, **filters):
    return any(_exists(doctype, **filters, **{field: value}) for field in fields)


def _registry_history(patient):
    practice, patient_id, party = (patient[field] for field in ("practice_id", "patient_id", "party_id"))
    party_fields = ("party_a", "party_b")
    if has_link_history(practice, patient_id):
        yield "ehr_historical_link"
    if _exists(desk.APPOINTMENT, registry_practice=practice, registry_patient=patient_id):
        yield "appointment"
    if _exists("OpenPractice Billing Case", registry_binding_sha256=registry_binding_fingerprint(practice, patient_id)):
        yield "charge"
    if _exists_on_side(same_person.EDGE, party_fields, party, practice=practice):
        yield "same_person_link"
    if _exists_on_side(identity_reviews.REVIEW, party_fields, party, practice=practice, state="pending") or _exists(
        "Registry Patient Role Hold", practice=practice, linked_patient=patient_id, state="open",
    ) or _exists("Registry Patient Role Hold", practice=practice, party=party, state="open"):
        yield "identity_review"
    if _exists_on_side(effects.DUPLICATE_WORK, ("duplicate_patient", "staying_patient"), patient_id,
                       practice=practice, state="open"):
        yield "duplicate_review"


def _assess(patient):
    # Lifetime absence must be supplied by each owning source. The current
    # acceptance site uses controlled evidence under the same practice lock.
    evidence = {}
    known = set(_registry_history(patient))
    if frappe.conf.get("registry_bench_acceptance") in (1, "1"):
        evidence = frappe.db.get_value(
            EVIDENCE, {"practice": patient["practice_id"], "patient": patient["patient_id"]},
            ["lifetime_activity_json", "ehr_state", "source_ref", "valid_until", "modified", *POSITIVE_EVIDENCE],
            as_dict=True, for_update=True,
        ) or {}
        known.update(kind for field, kind in POSITIVE_EVIDENCE.items() if evidence.get(field))
        if evidence.get("ehr_state") in {"active", "pending"}:
            known.add("ehr_active_link")
    return hard_delete_policy.assess(
        known, evidence.get("lifetime_activity_json"), valid_until=evidence.get("valid_until"),
        source_ref=evidence.get("source_ref"), revision=str(evidence["modified"]) if evidence else None,
        now=reviews.work_now(),
    )


def _route(patient, proposer_id):
    practice, office = patient["practice_id"], patient["office_id"]
    roster = reviews.authority_roster(practice, office, may_act=lambda grant: grant.capability == CAPABILITY)
    readable = reviews.readable_roster(practice, {office})
    proposer = next((member for member in roster if member.roster_id == proposer_id and member.act_role
                     and member.kind == "human" and member.roster_id in readable), None)
    if proposer is None:
        raise ApiFault(409, "action_held")
    affected = lifecycle.affected_parties(patient, practice_calendar_day(practice))
    excluded = affected | {member.party_id for member in roster if member.kind == "human"
                           and member.act_role and member.roster_id not in readable}
    parties = same_person.protected_members(practice, proposer.party_id)
    route = route_own_review(proposer, roster, proposer_parties=parties, excluded_parties=excluded)
    if route.mode in {"one_person", "awaiting_accountant"} and proposer.party_id not in affected:
        return OwnReviewRoute("awaiting_independent_reviewer", proposer_id, None, route.roster_evidence)
    if route.mode == "one_person" and any(
        member.kind == "human" and member.roster_id != proposer_id and member.act_role for member in roster
    ):
        return OwnReviewRoute("awaiting_independent_reviewer", proposer_id, None, route.roster_evidence)
    return route


def _hold(actor, patient_id, code, request_id, *, review_id=None):
    audit.record_event(actor, action="hold_hard_delete", request_id=request_id, reason_code=code,
                       subjects=[patient_id] + ([review_id] if review_id else []))
    return EligibilityHold(code)


def parse_proposal(command):
    closed_fields(command, {"patient_id", "expected_revision", "reason_code"})
    if command["reason_code"] != REASON:
        raise ApiFault(400, "invalid_request")
    return {**command, "patient_id": opaque_id(command["patient_id"]),
            "expected_revision": opaque_id(command["expected_revision"])}


def open_review(patient, actor, command, *, tokens, key, request_id):
    practice, patient_id, party = (patient[field] for field in ("practice_id", "patient_id", "party_id"))
    name = tokens.fingerprint("hard-delete-review-key", [practice, actor.roster_id, opaque_id(key)])
    prior = frappe.db.get_value(reviews.REVIEW, {"practice": practice, "name": name}, "*",
                               as_dict=True, for_update=True)
    if prior:
        if reviews._proposal(prior, tokens)["command"] != command:
            raise ApiFault(409, "idempotency_conflict")
        return reviews.review_summary(prior)
    if command["expected_revision"] != patient["revision"]:
        return _hold(actor, patient_id, "stale_revision", request_id)
    evidence = _assess(patient)
    if evidence.blocker:
        return _hold(actor, patient_id, evidence.blocker, request_id)
    route = _route(patient, actor.roster_id)
    proposed = {"command": command, "evidence_basis": evidence.basis}
    event = audit.record_event(
        actor, action="open_own_record", request_id=request_id, subjects=[name, patient_id, party],
        after={"proposed_action": proposed, "route": route.mode, "subject_role": "patient"},
        reason_code=REASON, value_owner=patient_id,
    )
    item = frappe.get_doc({
        "doctype": reviews.REVIEW, "purpose": KIND, "practice": practice, "patient": patient_id,
        "office": patient["office_id"], "subject_party": party,
        "proposer_roster": actor.roster_id, "proposer_role": actor.role, "owner_roster": route.owner,
        "state": "pending", "route": route.mode, "due_at": reviews.review_due(), "proposal_event": event,
        "intent_digest": tokens.fingerprint("own-review-proposal", proposed), "revision": uuid4().hex,
    }).insert(ignore_permissions=True, set_name=name)
    return reviews.review_summary(item)


def visible_route(review, actor, patient):
    route = _route(patient, review.proposer_roster)
    if actor.roster_id not in {review.proposer_roster, route.owner}:
        raise ApiFault(404, "not_found")
    return route


def _comparison(review, actor, patient, tokens):
    route = visible_route(review, actor, patient)
    proposal = reviews._proposal(review, tokens)
    assessment = _assess(patient)
    blocker = hard_delete_policy.confirmation_blocker(assessment, tuple(proposal["evidence_basis"]))
    if not blocker and (review.state != "pending" or proposal["command"]["expected_revision"] != patient["revision"]):
        blocker = "stale_revision"
    scope = [actor.practice_id, actor.roster_id, frappe.session.sid]
    proof = {"review_id": review.name, "revision": review.revision, "basis": proposal["evidence_basis"]}
    plan = None
    if not blocker and reviews._can_decide(route, actor):
        try:
            plan = removal_scope.prepare(patient, review, route)
        except audit.AuditUnavailable:
            blocker = "scope_unavailable"
        else:
            proof["removal_scope"] = tokens.fingerprint("hard-delete-removal-plan", plan)
    return proposal["command"], route, blocker, scope, proof, plan


def read_review(review, actor, patient, *, tokens, request_id):
    command, route, blocker, scope, proof, plan = _comparison(review, actor, patient, tokens)
    can_confirm = not blocker and reviews._can_decide(route, actor)
    audit.record_event(actor, action="read_hard_delete_eligibility", request_id=request_id,
                       subjects=[review.name, patient["patient_id"], patient["party_id"]])
    return {
        **reviews.review_summary(review, route), "patient_id": command["patient_id"],
        "patient_revision": command["expected_revision"], "reason_code": command["reason_code"],
        "eligible": blocker is None, "blocker": blocker, "can_confirm_eligibility": can_confirm,
        "removal_scope": plan["removal_scope"] if can_confirm else None,
        "comparison": tokens.seal(KIND, scope, proof) if can_confirm else None,
    }


def recheck(review, actor, patient, payload, *, tokens, request_id):
    """Recheck the signed comparison and current evidence in the removal transaction."""
    closed_fields(payload, {"practice_id", "review_id", "review_revision", "patient_id", "expected_revision",
                            "reason_code", "confirmed_scope", "comparison"})
    if payload["confirmed_scope"] is not True:
        raise ApiFault(400, "invalid_request")
    command, route, blocker, scope, proof, plan = _comparison(review, actor, patient, tokens)
    if not reviews._can_decide(route, actor):
        return _hold(actor, patient["patient_id"], "action_held", request_id, review_id=review.name)
    if not blocker and (payload["review_revision"] != review.revision
                        or any(payload[field] != command[field] for field in command)
                        or tokens.open(payload["comparison"], KIND, scope) != proof):
        blocker = "stale_revision"
    if blocker:
        return _hold(actor, patient["patient_id"], blocker, request_id, review_id=review.name)
    return ConfirmedRemoval(route, plan)


def remove(review, actor, patient, payload, *, tokens, request_id, receipt_name, receipt_intent):
    result = recheck(review, actor, patient, payload, tokens=tokens, request_id=request_id)
    if isinstance(result, EligibilityHold):
        return result
    if result.route.mode == "one_person":
        reviews.create_accountant_notice(review, actor, result.route, request_id)
        frappe.db.set_value(reviews.REVIEW, review.name, {
            "state": "approved", "route": result.route.mode, "decider_roster": actor.roster_id,
            "decision_revision": review.revision, "revision": uuid4().hex,
        })
    plan = result.plan
    patient_id = patient["patient_id"]
    removal_scope.apply(plan)
    evidence = audit.redact_removed_patient(
        actor, patient_id, expected_values=plan["audit_values"], request_id=request_id,
        removed_party=plan["removed_party"], removed_rows=plan["removed_rows"],
        removal_scope=plan["removal_scope"], receipt_office=patient["office_id"],
    )
    receipts.record(receipt_name, receipt_intent, patient_id, result_ref=evidence["tombstone_id"])
    return {
        "patient_id": patient_id, "tombstone_id": evidence["tombstone_id"],
        "backup_copies": evidence["backup_copies"], "removal_scope": plan["removal_scope"],
    }
