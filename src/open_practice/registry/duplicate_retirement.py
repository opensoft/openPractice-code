"""Named, scoped retirement of a duplicate patient role."""

from dataclasses import asdict, dataclass, replace
from uuid import uuid4

import frappe

from open_practice import frappe_session_desk as desk

from . import audit, identity_reviews, owner_links, patients, reviews, same_person
from .authority import OwnReviewRoute, route_own_review
from .dependencies import retirement_blocker, retirement_evidence
from .fact_commands import parse_read_date, practice_calendar_day
from .frappe_context import authorize_request
from .transport import ApiFault, closed_fields, opaque_id


CAPABILITY = "patient.identity.retire"
KIND = "duplicate_retirement"
REVIEW = identity_reviews.REVIEW
WORK = "Registry Duplicate Work"
ACTION_FIELDS = {
    "duplicate_patient_id", "staying_patient_id", "expected_duplicate_revision", "expected_staying_revision",
    "effective_on",
}


@dataclass(frozen=True)
class RetirementHold:
    code: str
    work_id: str


def _actor(practice):
    return authorize_request(practice_id=practice, capability=CAPABILITY, for_update=True)


def _scope(actor):
    return [actor.practice_id, actor.roster_id, frappe.session.sid]


def _action(payload):
    closed_fields(payload, ACTION_FIELDS)
    action = {name: opaque_id(payload[name]) for name in ACTION_FIELDS - {"effective_on"}}
    action["effective_on"] = parse_read_date({"as_of": payload["effective_on"]})
    if action["duplicate_patient_id"] == action["staying_patient_id"]:
        raise ApiFault(400, "invalid_request")
    return action


def _patients(actor, action):
    practice = actor.practice_id
    duplicate = patients.get_patient(practice, action["duplicate_patient_id"])
    staying = patients.get_patient(practice, action["staying_patient_id"])
    offices = {duplicate["office_id"], staying["office_id"]}
    if actor.roster_id not in reviews.readable_roster(practice, offices):
        raise ApiFault(404, "not_found")
    return duplicate, staying, offices


def _current(practice, duplicate, staying, action, tokens):
    today = practice_calendar_day(practice)
    now = reviews.work_now()
    group = same_person.members(practice, duplicate["party_id"])
    left = retirement_evidence(practice, duplicate["patient_id"], now)
    right = retirement_evidence(practice, staying["patient_id"], now)
    future = frappe.db.get_values(desk.APPOINTMENT, {
        "registry_practice": practice, "registry_patient": duplicate["patient_id"], "day": [">", today],
    }, "name", limit=1, for_update=True)
    affected = same_person.protected_members(practice, duplicate["party_id"])
    affected.update(same_person.protected_members(practice, staying["party_id"]))
    edges = frappe.db.get_values(same_person.EDGE, {
        "practice": practice, "party_a": ["in", sorted(group)], "party_b": ["in", sorted(group)],
    }, ["name", "signer", "revision"], order_by="name asc", for_update=True)
    known = [asdict(entry) if entry is not None else None for entry in (left, right)]
    basis = tokens.fingerprint("duplicate-retirement-basis", {
        "proposal": action, "records": [duplicate["revision"], staying["revision"]],
        "group": sorted(group), "protected_parties": sorted(affected), "links": edges,
        "evidence": known, "future_appointment": bool(future),
    })
    # A future retirement is committed now and takes effect on its stated date.
    # An already scheduled retirement still occupies the same patient role.
    blocker = retirement_blocker(
        left, right,
        duplicate_active=duplicate["active"] and not duplicate.get("deactivated_on"),
        staying_active=staying["active"] and not staying.get("deactivated_on"),
        same_group=staying["party_id"] in group, future_appointment=bool(future),
    )
    return basis, blocker, affected, edges, known


def _route(practice, proposer_id, offices, affected, edges):
    roster = reviews.authority_roster(practice, None, may_act=lambda grant: grant.capability == CAPABILITY)
    readable = reviews.readable_roster(practice, offices)
    holders = {member.roster_id: member for member in roster if member.kind == "human" and member.act_role}
    proposer = holders.get(proposer_id)
    if proposer is None or proposer_id not in readable:
        raise ApiFault(409, "action_held")
    signers = {signer for _, signer, _ in edges if signer}
    signer_parties = {
        value for (value,) in frappe.db.get_values(
            "Registry Roster Binding", {"practice": practice, "name": ["in", sorted(signers)]},
            "party_id", for_update=True,
        ) if value
    } if signers else set()
    conflicts = {
        member.roster_id for member in roster if member.kind == "human" and member.party_id
        and not same_person.protected_members(practice, member.party_id).isdisjoint(affected)
    }
    for member in roster:
        if member.kind == "human" and member.party_id and signer_parties and not signer_parties.isdisjoint(
            same_person.protected_members(practice, member.party_id)
        ):
            signers.add(member.roster_id)
    excluded = signers | conflicts
    own_record = proposer_id in conflicts
    filtered = []
    for member in roster:
        if member.kind == "human" and (
            member.roster_id in excluded or (member.act_role and member.roster_id not in readable)
        ):
            member = replace(member, act_role=None, accountant=False)
        elif member.kind == "agent" and not own_record:
            # Only a named human can supply the separate duplicate-retirement signature.
            member = replace(member, act_role=None)
        filtered.append(member)
    proposer_parties = same_person.protected_members(practice, proposer.party_id)
    route = route_own_review(proposer, filtered, proposer_parties=proposer_parties, excluded_parties=affected)
    if route.mode == "one_person" and own_record and set(holders) - {proposer_id}:
        return OwnReviewRoute("awaiting_independent_reviewer", proposer_id, None, route.roster_evidence)
    return route


def _work(actor, action, code, *, tokens, request_id, owner=None, evidence=None):
    if code == "relationship_review":
        kind = code
    else:
        kind = "ehr_identity_conflict" if code == "ehr_identity_conflict" else "retirement_hold"
    duplicate, staying = action["duplicate_patient_id"], action["staying_patient_id"]
    targets = sorted((duplicate, staying)) if kind == "ehr_identity_conflict" else [duplicate, staying]
    name = tokens.fingerprint("duplicate-work", [actor.practice_id, kind, code, targets])
    if not frappe.db.exists(WORK, name):
        frappe.get_doc({
            "doctype": WORK, "practice": actor.practice_id, "duplicate_patient": duplicate,
            "staying_patient": staying, "kind": kind, "reason_code": code,
            "owner_roster": owner or actor.roster_id, "state": "open", "due_at": reviews.review_due(),
        }).insert(ignore_permissions=True, set_name=name)
    audit.record_event(
        actor, action="record_duplicate_work", request_id=request_id, subjects=[name, duplicate, staying],
        reason_code=code,
        after={"kind": kind, "review_categories": ["coverages", "guarantor_assignment", "preferences"]}
        if kind == "relationship_review" else ({"source_evidence": evidence} if evidence is not None else None),
    )
    return name


def _hold(actor, action, code, *, tokens, request_id, owner=None, evidence=None):
    return RetirementHold(code, _work(actor, action, code, tokens=tokens, request_id=request_id,
                                     owner=owner, evidence=evidence))


def _read_proposal(review, tokens):
    value = audit.read_event_after(
        review.practice, review.proposal_event, action="open_duplicate_retirement",
        subjects=[review.name, review.party_a, review.party_b],
    )
    if review.intent_digest != tokens.fingerprint("duplicate-retirement-proposal", value["action"]):
        raise audit.AuditUnavailable("Duplicate retirement evidence did not verify.")
    return value


def open_review(payload, practice, request_id, *, tokens, key):
    closed_fields(payload, {"practice_id", "kind", "proposed_action"})
    actor = _actor(practice)
    action = _action(payload["proposed_action"])
    duplicate, staying, offices = _patients(actor, action)
    name = tokens.fingerprint("open-duplicate-retirement", [practice, actor.roster_id, opaque_id(key)])
    intent = tokens.fingerprint("duplicate-retirement-proposal", action)
    existing = frappe.db.get_value(REVIEW, name, "*", as_dict=True, for_update=True)
    if existing:
        if existing.intent_digest != intent:
            raise ApiFault(409, "idempotency_conflict")
        return reviews.review_summary(existing)
    if (duplicate["revision"], staying["revision"]) != (
        action["expected_duplicate_revision"], action["expected_staying_revision"],
    ):
        return _hold(actor, action, "stale_revision", tokens=tokens, request_id=request_id)
    basis, blocker, affected, edges, source = _current(practice, duplicate, staying, action, tokens)
    if blocker:
        return _hold(actor, action, blocker, tokens=tokens, request_id=request_id, evidence=source)
    route = _route(practice, actor.roster_id, offices, affected, edges)
    work = _work(actor, action, "relationship_review", tokens=tokens, request_id=request_id)
    pair = [duplicate["party_id"], staying["party_id"]]
    event = audit.record_event(
        actor, action="open_duplicate_retirement", request_id=request_id, subjects=[name, *pair],
        after={"action": action, "basis": basis, "relationship_work": work, "source_evidence": source},
    )
    item = frappe.get_doc({
        "doctype": REVIEW, "practice": practice, "kind": KIND, "party_a": pair[0], "party_b": pair[1],
        "proposer_roster": actor.roster_id, "owner_roster": route.owner, "state": "pending", "route": route.mode,
        "revision": uuid4().hex, "due_at": reviews.review_due(), "proposal_event": event, "intent_digest": intent,
    }).insert(ignore_permissions=True, set_name=name)
    return {**reviews.review_summary(item), "relationship_work_id": work}


def _load(actor, review_id, tokens):
    review = identity_reviews._load(actor.practice_id, review_id, KIND)
    saved = _read_proposal(review, tokens)
    duplicate, staying, offices = _patients(actor, saved["action"])
    if [duplicate["party_id"], staying["party_id"]] != [review.party_a, review.party_b]:
        raise audit.AuditUnavailable("Duplicate retirement party references did not verify.")
    return review, saved, duplicate, staying, offices


def _visible_route(actor, review, offices, affected, edges):
    route = _route(review.practice, review.proposer_roster, offices, affected, edges) if review.state == "pending" else None
    if actor.roster_id not in {review.proposer_roster, route.owner if route else review.decider_roster}:
        raise ApiFault(404, "not_found")
    return route


def read_review(payload, practice, request_id, *, tokens):
    closed_fields(payload, {"practice_id", "kind", "review_id"})
    actor = _actor(practice)
    review, saved, duplicate, staying, offices = _load(actor, payload["review_id"], tokens)
    basis, blocker, affected, edges, _ = _current(practice, duplicate, staying, saved["action"], tokens)
    route = _visible_route(actor, review, offices, affected, edges)
    stale = review.state == "pending" and basis != saved["basis"]
    can_decide = bool(route and route.owner == actor.roster_id and route.mode in {"independent", "one_person"}
                      and not blocker and not stale)
    sides = [{key: row[key] for key in ("patient_id", "party_id", "legal_name", "birth_date", "active", "revision")}
             for row in (duplicate, staying)]
    audit.record_event(actor, action="read_duplicate_comparison", request_id=request_id, subjects=[
        review.name, duplicate["patient_id"], staying["patient_id"], review.party_a, review.party_b,
    ])
    return {
        **reviews.review_summary(review, route), "effective_on": saved["action"]["effective_on"],
        "duplicate": sides[0], "staying": sides[1], "relationship_work_id": saved["relationship_work"],
        "can_decide": can_decide, "stale_proposal": stale, "blocker": blocker if route else None,
        "comparison": tokens.seal(KIND, _scope(actor), {
            "review_id": review.name, "revision": review.revision, "basis": basis,
        }) if can_decide else None,
    }


def retire(payload, practice, request_id, *, tokens):
    closed_fields(payload, {"practice_id", "review_id", "review_revision", "comparison", "confirmed_comparison"}
                  | ACTION_FIELDS)
    if payload["confirmed_comparison"] is not True:
        raise ApiFault(400, "invalid_request")
    actor = _actor(practice)
    review, saved, duplicate, staying, offices = _load(actor, payload["review_id"], tokens)
    action = _action({field: payload[field] for field in ACTION_FIELDS})
    if action != saved["action"]:
        raise ApiFault(409, "stale_revision")
    digest = tokens.fingerprint("duplicate-retirement-decision", payload)
    subjects = [review.name, duplicate["patient_id"], staying["patient_id"], saved["relationship_work"]]
    if review.state != "pending":
        _visible_route(actor, review, offices, set(), [])
        if actor.roster_id == review.decider_roster and digest == review.decision_digest:
            return audit.read_event_after(
                practice, review.decision_event, action="retire_duplicate", subjects=subjects,
            )["receipt"]
        raise ApiFault(409, "stale_revision")

    basis, blocker, affected, edges, source = _current(practice, duplicate, staying, action, tokens)
    route = _visible_route(actor, review, offices, affected, edges)
    if route.owner != actor.roster_id or route.mode not in {"independent", "one_person"}:
        raise ApiFault(409, "action_held")
    if blocker:
        return _hold(actor, action, blocker, tokens=tokens, request_id=request_id,
                     owner=review.proposer_roster, evidence=source)
    revision = opaque_id(payload["review_revision"])
    proof = tokens.open(payload["comparison"], KIND, _scope(actor))
    if (revision != review.revision or basis != saved["basis"]
            or proof != {"review_id": review.name, "revision": revision, "basis": basis}):
        return _hold(actor, action, "stale_revision", tokens=tokens, request_id=request_id, owner=review.proposer_roster)
    work = frappe.db.get_value(WORK, {
        "practice": practice, "name": saved["relationship_work"], "kind": "relationship_review",
        "duplicate_patient": duplicate["patient_id"], "staying_patient": staying["patient_id"],
    }, "name", for_update=True)
    if not work:
        return _hold(actor, action, "relationship_review_required", tokens=tokens, request_id=request_id)

    change = {"active": 0, "deactivated_on": action["effective_on"], "deactivation_reason": "duplicate",
              "revision_token": uuid4().hex}
    frappe.db.set_value("Registry Patient Role", duplicate["patient_id"], change)
    receipt = {
        "status": "approved", "review_id": review.name, "duplicate_patient_id": duplicate["patient_id"],
        "staying_patient_id": staying["patient_id"], "duplicate_revision": change["revision_token"],
        "staying_revision": staying["revision"], "effective_on": change["deactivated_on"],
        "reason_code": "duplicate", "relationship_work_id": work,
        "duplicate_active": practice_calendar_day(practice) < change["deactivated_on"],
    }
    event = audit.record_event(
        actor, action="retire_duplicate", request_id=request_id, subjects=subjects, reason_code="duplicate",
        before={"active": duplicate["active"], "revision": duplicate["revision"]},
        after={"receipt": receipt, "source_evidence": source, "basis": basis,
               "route": route.mode, "roster": route.roster_evidence},
    )
    frappe.db.set_value(REVIEW, review.name, {
        "state": "approved", "revision": uuid4().hex, "route": route.mode, "owner_roster": route.owner,
        "decider_roster": actor.roster_id, "decision_digest": digest, "decision_event": event,
    })
    if route.mode == "one_person":
        reviews.create_accountant_notice(review, actor, route, request_id, subject_role=KIND)
    return receipt


def list_reviews(payload, practice, request_id, *, tokens):
    closed_fields(payload, {"practice_id"}, {"after"})
    actor = _actor(practice)

    def project(row):
        _, saved, duplicate, staying, offices = _load(actor, row.name, tokens)
        _, _, affected, edges, _ = _current(practice, duplicate, staying, saved["action"], tokens)
        route = _visible_route(actor, row, offices, affected, edges)
        return {**reviews.review_summary(row, route), "kind": KIND}

    items, cursor = identity_reviews._visible_page(
        payload, actor, tokens, "duplicate-review-cursor", REVIEW,
        {"practice": practice, "kind": KIND, "state": "pending"}, project,
    )
    audit.record_event(actor, action="list_duplicate_reviews", request_id=request_id,
                       subjects=[item["review_id"] for item in items])
    return {"items": items, "next_cursor": cursor}


def work_reader(practice, *, for_update=False):
    try:
        return owner_links.manager(practice, for_update=for_update), True
    except (frappe.PermissionError, ApiFault):
        return authorize_request(practice_id=practice, capability=CAPABILITY, for_update=for_update), False


def list_work(payload, practice, request_id, *, tokens):
    closed_fields(payload, {"practice_id"}, {"after"})
    actor, manager = work_reader(practice, for_update=True)
    scope = _scope(actor)
    filters = {"practice": practice, "state": "open"}
    if "after" in payload:
        after = tokens.open(payload["after"], "duplicate-work-cursor", scope)["after"]
        filters["name"] = [">", opaque_id(after)]
    now = reviews.work_now()
    visible = {"owner_roster": actor.roster_id}
    if manager:
        visible["due_at"] = ["<", now]
    rows = frappe.get_all(WORK, filters=filters, or_filters=visible, order_by="name asc", limit_page_length=26,
                          fields=["name", "kind", "reason_code", "owner_roster", "state", "due_at"])
    items = [{"work_id": row.name, "kind": row.kind, "reason_code": row.reason_code,
              "owner_roster": row.owner_roster, "status": row.state, "past_due": row.due_at < now,
              "due_at": reviews.format_due_at(row.due_at)} for row in rows[:25]]
    audit.record_event(actor, action="list_duplicate_work", request_id=request_id,
                       subjects=[item["work_id"] for item in items])
    cursor = tokens.seal("duplicate-work-cursor", scope, {"after": rows[24].name}) if len(rows) > 25 else None
    return {"items": items, "next_cursor": cursor}
