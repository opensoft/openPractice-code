"""Scoped own-record review for dated patient lifecycle commands."""

from uuid import uuid4

import frappe

from . import audit, lifecycle, reviews, same_person
from .authority import OwnReviewRoute, route_own_review
from .fact_commands import practice_calendar_day
from .transport import ApiFault, closed_fields, opaque_id


KIND = "patient_lifecycle"


def _route(patient, proposer_id, day):
    practice, office = patient["practice_id"], patient["office_id"]
    roster = reviews.authority_roster(practice, office, may_act=lambda grant: grant.capability == lifecycle.CAPABILITY)
    readable = reviews.readable_roster(practice, {office})
    proposer = next((member for member in roster if member.roster_id == proposer_id and member.act_role
                     and member.kind == "human" and member.roster_id in readable), None)
    affected = lifecycle.affected_parties(patient, day) | lifecycle.affected_parties(
        patient, practice_calendar_day(practice),
    )
    if not proposer or proposer.party_id not in affected:
        raise ApiFault(409, "action_held")
    excluded = affected | {member.party_id for member in roster if member.kind == "human"
                           and member.act_role and member.roster_id not in readable}
    proposer_parties = same_person.protected_members(practice, proposer.party_id)
    route = route_own_review(proposer, roster, proposer_parties=proposer_parties, excluded_parties=excluded)
    if route.mode == "one_person" and any(
        member.kind == "human" and member.roster_id != proposer_id and member.act_role for member in roster
    ):
        return OwnReviewRoute("awaiting_independent_reviewer", proposer_id, None, route.roster_evidence)
    return route


def read_command(payload):
    if not isinstance(payload, dict) or "operation" not in payload:
        raise ApiFault(400, "invalid_request")
    return lifecycle.parse_command({key: value for key, value in payload.items() if key != "operation"},
                                   payload["operation"])


def open_review(patient, actor, command, *, tokens, key, request_id):
    practice, office, patient_id, party = (patient[field] for field in (
        "practice_id", "office_id", "patient_id", "party_id",
    ))
    name = tokens.fingerprint("lifecycle-review-key", [practice, actor.roster_id, opaque_id(key)])
    intent = tokens.fingerprint("own-review-proposal", command)
    prior = frappe.db.get_value(reviews.REVIEW, {"practice": practice, "name": name},
                                 "*", as_dict=True, for_update=True)
    if prior:
        if prior.intent_digest != intent:
            raise ApiFault(409, "idempotency_conflict")
        return reviews.review_summary(prior)
    lifecycle.current_state(patient, command)
    route = _route(patient, actor.roster_id, command["effective_on"])
    event = audit.record_event(
        actor, action="open_own_record", request_id=request_id, subjects=[name, patient_id, party],
        reason_code=KIND, after={"proposed_action": command, "route": route.mode, "subject_role": "patient"},
        value_owner=patient_id,
    )
    item = frappe.get_doc({
        "doctype": reviews.REVIEW, "purpose": KIND, "practice": practice, "patient": patient_id,
        "office": office, "subject_party": party, "proposer_roster": actor.roster_id, "proposer_role": actor.role,
        "owner_roster": route.owner, "route": route.mode, "state": "pending", "due_at": reviews.review_due(),
        "proposal_event": event, "intent_digest": intent, "revision": uuid4().hex,
    }).insert(ignore_permissions=True, set_name=name)
    return reviews.review_summary(item)


def scoped_review(practice, review_id, authorize):
    review = reviews._get(practice, review_id, purpose=KIND)
    actor = authorize(review.office)
    patient = reviews._subject(review)
    return review, actor, patient


def _visible_route(review, actor, patient, command):
    route = _route(patient, review.proposer_roster, command["effective_on"]) if review.state == "pending" else None
    if actor.roster_id not in {review.proposer_roster, route.owner if route else review.decider_roster}:
        raise ApiFault(404, "not_found")
    return route


def read_review(review, actor, patient, *, tokens, request_id):
    command = reviews._proposal(review, tokens)
    route = _visible_route(review, actor, patient, command)
    stale = command["expected_revision"] != patient["revision"]
    audit.record_event(actor, action="read_lifecycle_review", request_id=request_id,
                       subjects=[review.name, review.patient, review.subject_party])
    return {
        **reviews.review_summary(review, route),
        "can_decide": reviews._can_decide(route, actor) and not stale,
        "stale_proposal": review.state == "pending" and stale,
        "proposed_action": command,
    }


def decide(review, actor, patient, *, revision, decision, tokens, request_id, submitted_command=None):
    revision = opaque_id(revision)
    if decision not in ("approve", "reject"):
        raise ApiFault(400, "invalid_request")
    command = reviews._proposal(review, tokens)
    if submitted_command is not None and submitted_command != command:
        raise ApiFault(409, "stale_revision")
    route = _visible_route(review, actor, patient, command)
    accepted = decision == "approve"
    state = "approved" if accepted else "rejected"
    if route is None:
        if (review.state, review.decider_roster, review.decision_revision) != (state, actor.roster_id, revision):
            raise ApiFault(409, "stale_revision")
    else:
        if review.revision != revision:
            raise ApiFault(409, "stale_revision")
        if not reviews._can_decide(route, actor):
            raise ApiFault(409, "action_held")
    result = {}
    if accepted:
        result = lifecycle.execute(
            patient, actor, command, tokens=tokens, key=review.name, request_id=request_id, review_id=review.name,
        )
    if route is None:
        return {**reviews.review_summary(review), **result}
    if accepted and route.mode == "one_person":
        reviews.create_accountant_notice(review, actor, route, request_id)
    return {**reviews.finish_review(review, actor, route, revision, decision, request_id), **result}
