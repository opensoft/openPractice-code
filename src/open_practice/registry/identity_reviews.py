"""Scoped evidence, comparison and named decisions for same-person links."""

from collections import defaultdict
from dataclasses import replace
import hmac
import json
from uuid import uuid4

import frappe

from . import audit, reviews, same_person
from .authority import OwnReviewRoute, route_own_review
from .frappe_context import authorize_request
from .transport import ApiFault, closed_fields, opaque_id


CAPABILITY = "patient.identity.link"
KIND = "same_person_link"
REVIEW = "Registry Person Link Review"
EDGE = "Registry Same Person Edge"


def _load(practice, review_id):
    row = frappe.db.get_value(
        REVIEW, {"practice": practice, "name": opaque_id(review_id)}, "*", as_dict=True, for_update=True,
    )
    if not row:
        raise ApiFault(404, "not_found")
    return row


def _subject_rows(practice, pair):
    components = [same_person.members(practice, party) for party in pair]
    group = set.union(*components)
    parties = frappe.db.get_values(
        "Registry Party", {"practice": practice, "kind": "person", "name": ["in", list(pair)]},
        ["name", "legal_name_json", "birth_date", "modified"], as_dict=True,
        order_by="name asc", for_update=True,
    )
    if {row.name for row in parties} != set(pair):
        raise ApiFault(404, "not_found")
    patients = frappe.db.get_values(
        "Registry Patient Role", {"practice": practice, "party": ["in", sorted(group)]},
        ["name", "party", "office", "active", "revision_token"], as_dict=True,
        order_by="name asc", for_update=True,
    )
    display_offices = {row.office for row in patients if row.party in pair}
    return components, group, parties, patients, display_offices


def _readable_roster(practice, offices):
    active_offices = {row[0] for row in frappe.db.get_values(
        "Registry Office", {"practice": practice, "active": 1}, "name", for_update=True,
    )}
    bindings = frappe.db.get_values(
        "Registry Roster Binding", {"practice": practice, "active": 1}, "name", for_update=True,
    )
    scopes = defaultdict(set)
    if bindings:
        rows = frappe.db.get_values(
            "Registry Staff Grant",
            {"roster_binding": ["in", [row[0] for row in bindings]], "capability": "patient.read", "active": 1},
            ["roster_binding", "office"], for_update=True,
        )
        for roster_id, office in rows:
            scopes[roster_id].add(office or None)
    return {roster_id for (roster_id,) in bindings
            if None in scopes[roster_id] or offices <= (scopes[roster_id] & active_offices)}


def _route(practice, proposer_id, group, readable):
    roster = reviews.authority_roster(practice, None, may_act=lambda grant: grant.capability == CAPABILITY)
    roster = [member if member.kind == "agent" or member.roster_id in readable else replace(member, act_role=None)
              for member in roster]
    proposer = next((member for member in roster
                     if member.roster_id == proposer_id and member.kind == "human" and member.act_role), None)
    if not proposer:
        raise ApiFault(409, "action_held")
    proposer_parties = same_person.members(practice, proposer.party_id)
    own_record = bool(proposer_parties & group)
    related = (proposer_parties | group) if own_record else proposer_parties
    roster = [replace(member, party_id=proposer.party_id) if member.party_id in related else member
              for member in roster]
    route = route_own_review(proposer, roster, excluded_parties=group)
    if own_record or route.mode == "independent":
        return route
    return OwnReviewRoute("awaiting_independent_reviewer", proposer.roster_id, None, route.roster_evidence)


def _basis(tokens, components, parties, patients, sides):
    return tokens.fingerprint("same-person-review-basis", {
        "components": [sorted(component) for component in components],
        "parties": [[row.name, str(row.modified)] for row in parties],
        "patients": patients,
        "comparison": sides,
    })


def _active_edge(practice, pair):
    return frappe.db.get_value(
        EDGE, {"practice": practice, "party_a": pair[0], "party_b": pair[1], "ended_at": ["is", "not set"]},
        "name", for_update=True,
    )


def _actor(practice):
    return authorize_request(practice_id=practice, capability=CAPABILITY, for_update=True)


def open_review(payload, practice, request_id, *, tokens, key):
    closed_fields(payload, {"practice_id", "kind", "proposed_action"})
    action = payload["proposed_action"]
    closed_fields(action, {"party_ids", "source_ref"})
    if not isinstance(action["party_ids"], list) or len(action["party_ids"]) != 2:
        raise ApiFault(400, "invalid_request")
    pair = sorted(opaque_id(party) for party in action["party_ids"])
    if pair[0] == pair[1]:
        raise ApiFault(400, "invalid_request")
    proposal = {"party_ids": pair, "source_ref": opaque_id(action["source_ref"])}
    actor = _actor(practice)
    name = tokens.fingerprint("same-person-review", [practice, actor.roster_id, opaque_id(key)])
    digest = tokens.fingerprint("same-person-proposal", proposal)
    existing = frappe.db.get_value(REVIEW, name, "*", as_dict=True, for_update=True)
    if existing:
        if not hmac.compare_digest(existing.intent_digest, digest):
            raise ApiFault(409, "idempotency_conflict")
        _comparison(existing, actor, tokens)
        return reviews.review_summary(existing)
    components, group, parties, patients, offices = _subject_rows(practice, pair)
    readable = _readable_roster(practice, offices)
    if actor.roster_id not in readable:
        raise ApiFault(404, "not_found")
    if _active_edge(practice, pair):
        raise ApiFault(409, "link_already_active")
    route = _route(practice, actor.roster_id, group, readable)
    sides = [_party_side(practice, row, patients) for row in parties]
    event_id = audit.record_event(
        actor, action="open_same_person_link", request_id=request_id, subjects=[name, *pair],
        after={"proposal": proposal, "basis": _basis(tokens, components, parties, patients, sides)},
    )
    item = frappe.get_doc({
        "doctype": REVIEW, "practice": practice, "party_a": pair[0], "party_b": pair[1],
        "proposer_roster": actor.roster_id, "owner_roster": route.owner, "state": "pending", "route": route.mode,
        "revision": uuid4().hex, "due_at": reviews.review_due(), "proposal_event": event_id, "intent_digest": digest,
    }).insert(ignore_permissions=True, set_name=name)
    return reviews.review_summary(item)


def _comparison(review, actor, tokens):
    pair = (review.party_a, review.party_b)
    components, group, parties, patients, offices = _subject_rows(review.practice, pair)
    readable = _readable_roster(review.practice, offices)
    if actor.roster_id not in readable:
        raise ApiFault(404, "not_found")
    route = None
    if review.state == "pending":
        route = _route(review.practice, review.proposer_roster, group, readable)
    if actor.roster_id not in {review.proposer_roster, route.owner if route else review.decider_roster}:
        raise ApiFault(404, "not_found")
    saved = audit.read_event_after(
        review.practice, review.proposal_event, action="open_same_person_link", subjects=[review.name, *pair],
    )
    proposal = saved["proposal"]
    if not hmac.compare_digest(review.intent_digest, tokens.fingerprint("same-person-proposal", proposal)):
        raise audit.AuditUnavailable("Same-person link evidence did not verify.")
    sides = [_party_side(review.practice, row, patients) for row in parties]
    current = _basis(tokens, components, parties, patients, sides)
    return route, sides, patients, proposal["source_ref"], current, saved["basis"] != current


def _comparison_scope(actor):
    return [actor.practice_id, actor.roster_id, frappe.session.sid]


def _party_side(practice, row, patients):
    role_kinds = []
    if any(patient.party == row.name for patient in patients):
        role_kinds.append("patient")
    if frappe.db.exists("Registry Guarantor Account", {"practice": practice, "party": row.name}):
        role_kinds.append("guarantor")
    if frappe.db.exists("Registry Roster Binding", {"practice": practice, "party_id": row.name, "active": 1}):
        role_kinds.append("staff")
    return {"party_id": row.name, "legal_name": json.loads(row.legal_name_json),
            "birth_date": str(row.birth_date) if row.birth_date else None, "role_kinds": role_kinds}


def read_review(payload, practice, request_id, *, tokens):
    closed_fields(payload, {"practice_id", "kind", "review_id"})
    actor = _actor(practice)
    review = _load(practice, payload["review_id"])
    route, sides, patients, source, current, stale = _comparison(review, actor, tokens)
    can_decide = bool(route and route.owner == actor.roster_id and route.mode in {"independent", "one_person"}
                      and not stale)
    displayed_patients = [patient.name for patient in patients if patient.party in (review.party_a, review.party_b)]
    audit.record_event(
        actor, action="read_same_person_comparison", request_id=request_id,
        subjects=[review.name, review.party_a, review.party_b, *displayed_patients],
    )
    return {
        **reviews.review_summary(review, route), "can_decide": can_decide,
        "stale_proposal": review.state == "pending" and stale, "source_ref": source,
        "parties": sides,
        "comparison": tokens.seal(KIND, _comparison_scope(actor), {
            "review_id": review.name, "revision": review.revision, "basis": current,
        }) if can_decide else None,
    }


def _receipt(review):
    return {**reviews.review_summary(review), "edge_id": review.edge}


def decide_review(payload, practice, request_id, *, tokens):
    closed_fields(payload, {"practice_id", "kind", "review_id", "review_revision", "decision", "comparison"},
                  {"confirmed_evidence"})
    decision = payload["decision"]
    if decision not in ("approve", "reject") or (decision == "approve" and payload.get("confirmed_evidence") is not True):
        raise ApiFault(400, "invalid_request")
    actor = _actor(practice)
    review = _load(practice, payload["review_id"])
    route, _, _, source, current, stale = _comparison(review, actor, tokens)
    signature = tokens.fingerprint("same-person-link-decision", payload)
    if review.state != "pending":
        if review.decider_roster == actor.roster_id and review.decision_digest == signature:
            return _receipt(review)
        raise ApiFault(409, "stale_revision")
    if route.owner != actor.roster_id or route.mode not in {"independent", "one_person"}:
        raise ApiFault(409, "action_held")
    revision = opaque_id(payload["review_revision"])
    if stale or revision != review.revision:
        raise ApiFault(409, "stale_revision")
    proof = tokens.open(payload["comparison"], KIND, _comparison_scope(actor))
    if proof != {"review_id": review.name, "revision": revision, "basis": current}:
        raise ApiFault(409, "stale_revision")
    pair = (review.party_a, review.party_b)
    approving = decision == "approve"
    if approving and _active_edge(practice, pair):
        raise ApiFault(409, "link_already_active")
    edge = uuid4().hex if approving else None
    event = audit.record_event(
        actor, action="decide_same_person_link", request_id=request_id, subjects=[review.name, *pair, *([edge] if edge else [])],
        after={"decision": decision, "source_ref": source, "route": route.mode, "comparison_basis": current,
               "roster": route.roster_evidence},
        reason_code="verified_matching_identity" if approving else "link_declined",
    )
    if approving:
        frappe.get_doc({
            "doctype": EDGE, "practice": practice, "party_a": pair[0], "party_b": pair[1],
            "opened_at": reviews.work_now(), "signer": actor.roster_id, "evidence_ref": event,
            "review": review.name, "revision": uuid4().hex,
        }).insert(ignore_permissions=True, set_name=edge)
        if route.mode == "one_person":
            reviews.create_accountant_notice(review, actor, route, request_id, subject_role=KIND)
    changes = {"state": "approved" if approving else "rejected", "route": route.mode, "owner_roster": route.owner,
               "revision": uuid4().hex, "decider_roster": actor.roster_id, "decision_digest": signature, "edge": edge}
    frappe.db.set_value(REVIEW, review.name, changes)
    review.update(changes)
    return _receipt(review)
