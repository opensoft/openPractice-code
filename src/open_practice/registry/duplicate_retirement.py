"""Named, scoped retirement of a duplicate patient role."""

from dataclasses import asdict, dataclass, replace
from datetime import datetime, time, timezone
from uuid import uuid4

import frappe

from open_practice import frappe_session_desk as desk
from open_practice.site import registry_binding_fingerprint

from . import audit, effects, gateway_handoff, identity_reviews, owner_links, patients, reviews, same_person
from .authority import OwnReviewRoute, route_own_review
from .dependencies import retirement_blocker, retirement_decision_evidence
from .fact_commands import parse_read_date, practice_calendar_day, practice_local_time
from .frappe_context import authorize_request
from .transport import ApiFault, closed_fields, opaque_id


CAPABILITY = "patient.identity.retire"
KIND = "duplicate_retirement"
REVIEW = identity_reviews.REVIEW
WORK = effects.DUPLICATE_WORK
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


def _has_future_booking(practice, patient, local_now):
    scope = {"registry_practice": practice, "registry_patient": patient, "stage": ["!=", "cancelled"]}
    today = local_now.date().isoformat()
    if frappe.db.get_values(desk.APPOINTMENT, {**scope, "day": [">", today]}, "name", limit=1, for_update=True):
        return True
    slots = frappe.db.get_values(desk.APPOINTMENT, {**scope, "day": today}, "slot", for_update=True)
    for (slot,) in slots:
        minute = desk.local_booking_minute(slot)
        if minute is None:
            return True  # An unreadable slot cannot establish that the booking has passed.
        # Wall minutes can repeat or be skipped. Use the later instant across either clock change.
        start = datetime.combine(local_now.date(), time.fromisoformat(minute), local_now.tzinfo)
        if max(start.timestamp(), start.replace(fold=1).timestamp()) > local_now.timestamp():
            return True
    return False


def _desk_blocker(practice, patient):
    """Use current reads. A billing writer may already hold a row and need the practice lock."""
    binding = registry_binding_fingerprint(practice, patient)
    try:
        visits = frappe.db.sql(
            """SELECT a.name
                 FROM `tabOpenPractice Desk Appointment` a
                 LEFT JOIN `tabOpenPractice Billing Case` c
                   ON c.source_appointment = a.name AND c.docstatus = 1 AND a.stage = 'wrapped'
                  AND c.registry_binding_sha256 = %s
                WHERE a.registry_practice = %s AND a.registry_patient = %s
                  AND a.stage IN ('started', 'ended', 'wrapped') AND c.name IS NULL
                LIMIT 1 FOR UPDATE NOWAIT""",
            (binding, practice, patient),
        )
        if visits:
            return "uncharged_visit", visits[0][0]
        # A directly entered charge can have no appointment at all.
        charges = frappe.db.sql(
            """SELECT c.name
                 FROM `tabOpenPractice Billing Case` c
                 LEFT JOIN `tabOpenPractice Claim Batch` b
                   ON b.name = c.claim_batch AND b.docstatus = 1
                  AND TRIM(b.portal_reference) <> '' AND TRIM(b.phi_snapshot_ref) <> ''
                  AND b.frozen_billing <> '' AND LENGTH(b.file_sha256) = 64
                  AND BINARY b.file_sha256 REGEXP '^[a-f0-9]{64}$'
                  AND BINARY b.upload_file_sha256 = BINARY b.file_sha256
                WHERE c.registry_binding_sha256 = %s AND c.docstatus = 1 AND b.name IS NULL
                LIMIT 1 FOR UPDATE NOWAIT""",
            (binding,),
        )
    except frappe.QueryTimeoutError:
        return "dependency_unavailable", None
    return ("unbilled_charge", charges[0][0]) if charges else (None, None)


def _routing_inputs(practice, duplicate, staying, group):
    affected = same_person.protected_members(practice, duplicate["party_id"])
    affected.update(same_person.protected_members(practice, staying["party_id"]))
    edges = frappe.db.get_values(same_person.EDGE, {
        "practice": practice, "party_a": ["in", sorted(group)], "party_b": ["in", sorted(group)],
    }, ["name", "signer", "revision"], order_by="name asc", for_update=True)
    return affected, edges


def _current(practice, duplicate, staying, action, tokens):
    now = reviews.work_now()
    local_now = practice_local_time(practice, now=now.replace(tzinfo=timezone.utc))
    group = same_person.members(practice, duplicate["party_id"])
    left = retirement_decision_evidence(practice, duplicate["patient_id"], now)
    right = retirement_decision_evidence(practice, staying["patient_id"], now)
    future = _has_future_booking(practice, duplicate["patient_id"], local_now)
    affected, edges = _routing_inputs(practice, duplicate, staying, group)
    known = [asdict(entry) if entry is not None else None for entry in (left, right)]
    basis = tokens.fingerprint("duplicate-retirement-basis", {
        "proposal": action, "records": [duplicate["revision"], staying["revision"]],
        "group": sorted(group), "protected_parties": sorted(affected), "links": edges,
        "evidence": known, "future_appointment": future,
    })
    # A future retirement is committed now and takes effect on its stated date.
    # An already scheduled retirement still occupies the same patient role.
    blocker = retirement_blocker(
        left, right,
        duplicate_active=duplicate["active"] and not duplicate.get("deactivated_on"),
        staying_active=staying["active"] and not staying.get("deactivated_on"),
        same_group=staying["party_id"] in group, future_appointment=future,
    )
    # Native links can explain a hold, never replace the independent activity evidence.
    if blocker == "dependency_unavailable":
        targets = [
            effects.journal_target(practice, person["patient_id"], person["office_id"], tokens)
            for person in (duplicate, staying)
        ]
        if effects.distinct_targets(*targets):
            known.append({"journal_targets": targets})
            blocker = "ehr_identity_conflict"
    # A stale upstream all-clear cannot release a session recorded here.
    if not blocker:
        blocker, record = _desk_blocker(practice, duplicate["patient_id"])
        if blocker:
            # Keep both upstream observations and an opaque local witness in the protected audit.
            reference = tokens.fingerprint("duplicate-desk-hold", [practice, blocker, record]) if record else None
            known.append({"desk_hold": blocker, "reference": reference})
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


def _hold(actor, action, code, *, tokens, request_id, owner=None, evidence=None):
    pair = (action["duplicate_patient_id"], action["staying_patient_id"])
    work = effects.record_duplicate_work(actor, pair, code, tokens=tokens, request_id=request_id,
                                         owner=owner, evidence=evidence)
    return RetirementHold(code, work)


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
    work = effects.record_duplicate_work(
        actor, (duplicate["patient_id"], staying["patient_id"]), "relationship_review",
        tokens=tokens, request_id=request_id,
    )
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


def _load(actor, review_id, tokens, *, pending_only=False):
    review = identity_reviews._load(actor.practice_id, review_id, KIND)
    if pending_only and review.state != "pending":
        raise ApiFault(404, "not_found")
    saved = _read_proposal(review, tokens)
    duplicate, staying, offices = _patients(actor, saved["action"])
    if [duplicate["party_id"], staying["party_id"]] != [review.party_a, review.party_b]:
        raise audit.AuditUnavailable("Duplicate retirement party references did not verify.")
    return review, saved, duplicate, staying, offices


def _visible_route(actor, review, offices, affected, edges):
    route = _route(review.practice, review.proposer_roster, offices, affected, edges) if review.state == "pending" else None
    reviewer = route.owner if route else review.decider_roster
    if review.state == "superseded":
        reviewer = review.owner_roster
    if actor.roster_id not in {review.proposer_roster, reviewer}:
        raise ApiFault(404, "not_found")
    return route


def _work_state(practice, saved):
    action = saved["action"]
    return frappe.db.get_value(WORK, {
        "practice": practice, "name": saved["relationship_work"], "kind": "relationship_review",
        "duplicate_patient": action["duplicate_patient_id"], "staying_patient": action["staying_patient_id"],
    }, "state", for_update=True)


def crossing_retirements(practice, first, second):
    """Only signed retirements whose two parties were separated by this split."""
    parties = sorted(first | second)
    rows = frappe.db.get_values(REVIEW, {
        "practice": practice, "kind": KIND, "state": "approved",
        "party_a": ["in", parties], "party_b": ["in", parties],
    }, ["name", "practice", "party_a", "party_b", "proposal_event", "decision_event", "intent_digest"],
        as_dict=True, order_by="name asc", for_update=True)
    return [row for row in rows if (row.party_a in first) != (row.party_b in first)]


def split_retirement(review, patients, tokens):
    """Verify the decision without projecting retirement evidence into the split UI."""
    saved = _read_proposal(review, tokens)
    action = saved["action"]
    duplicate, staying = action["duplicate_patient_id"], action["staying_patient_id"]
    roles = {row.name: row.party for row in patients}
    if (roles.get(duplicate), roles.get(staying)) != (review.party_a, review.party_b):
        raise ApiFault(409, "action_held")
    receipt = audit.read_event_after(
        review.practice, review.decision_event, action="retire_duplicate",
        subjects=[review.name, duplicate, staying, saved["relationship_work"]],
    )["receipt"]
    state = _work_state(review.practice, saved)
    expected = {"review_id": review.name, "status": "approved", "reason_code": "duplicate",
                "duplicate_patient_id": duplicate, "staying_patient_id": staying,
                "relationship_work_id": saved["relationship_work"], "effective_on": action["effective_on"]}
    if state not in ("open", "resolved") or any(receipt.get(key) != value for key, value in expected.items()):
        raise ApiFault(409, "action_held")
    return {"review_id": review.name, "retired_party_id": review.party_a,
            "effective_on": action["effective_on"], "relationship_state": state}


def _parallel_reviews(review, route, offices, affected, edges):
    # Each party has one unique patient role. Only pending retirement requests
    # for these two parties can share the refused decision's relationship work.
    parties = sorted((review.party_a, review.party_b))
    rows = frappe.db.get_values(REVIEW, {
        "practice": review.practice, "kind": KIND, "state": "pending",
        "party_a": ["in", parties], "party_b": ["in", parties],
    }, ["name", "party_a", "party_b", "proposer_roster"], for_update=True, order_by="name asc")
    # The assigned owner can change while a proposal is open. Freeze the
    # current route per proposer, never the reviewer who was replaced.
    routes = {review.proposer_roster: (route.owner, route.mode)}
    parallel = {}
    for name, left, right, proposer in rows:
        if name == review.name or left == right:
            continue
        if proposer not in routes:
            try:
                current = _route(review.practice, proposer, offices, affected, edges)
                routes[proposer] = (current.owner, current.mode)
            except ApiFault as fault:
                if fault.code != "action_held":
                    raise
                # No eligible route remains for this proposer.
                routes[proposer] = (proposer, "awaiting_independent_reviewer")
        parallel[name] = routes[proposer]
    return parallel


def _resolve_pair_work(actor, saved, request_id):
    # Under the practice lock a refusal invalidates outstanding comparisons in
    # either direction. EHR conflicts, other pairs and split reviews are separate.
    action = saved["action"]
    pair = sorted((action["duplicate_patient_id"], action["staying_patient_id"]))
    rows = frappe.db.get_values(WORK, {
        "practice": actor.practice_id, "kind": "relationship_review", "state": "open",
        "duplicate_patient": ["in", pair], "staying_patient": ["in", pair],
    }, ["name", "duplicate_patient", "staying_patient"], for_update=True, order_by="name asc")
    closed = [(WORK, name) for name, left, right in rows if left != right]
    if (WORK, saved["relationship_work"]) not in closed:
        raise ApiFault(409, "stale_revision")
    for table, name in closed:
        frappe.db.set_value(table, name, {"state": "resolved"})
    audit.record_held_work(actor, closed, request_id=request_id)


def read_review(payload, practice, request_id, *, tokens):
    closed_fields(payload, {"practice_id", "kind", "review_id"})
    actor = _actor(practice)
    review, saved, duplicate, staying, offices = _load(actor, payload["review_id"], tokens)
    basis, blocker, affected, edges, _ = _current(practice, duplicate, staying, saved["action"], tokens)
    route = _visible_route(actor, review, offices, affected, edges)
    stale = review.state == "superseded" or (
        review.state == "pending" and (basis != saved["basis"] or _work_state(practice, saved) != "open")
    )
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


def _decision_route(actor, review, offices, affected, edges):
    route = _visible_route(actor, review, offices, affected, edges)
    if route.owner != actor.roster_id or route.mode not in {"independent", "one_person"}:
        raise ApiFault(409, "action_held")
    return route


def _matches_comparison(actor, review, saved, basis, payload, tokens):
    revision = opaque_id(payload["review_revision"])
    proof = tokens.open(payload["comparison"], KIND, _scope(actor))
    return (revision == review.revision and basis == saved["basis"]
            and proof == {"review_id": review.name, "revision": revision, "basis": basis})


def _finish(review, actor, route, state, digest, event):
    frappe.db.set_value(REVIEW, review.name, {
        "state": state, "revision": uuid4().hex, "route": route.mode, "owner_roster": route.owner,
        "decider_roster": actor.roster_id, "decision_digest": digest, "decision_event": event,
    })


def decline(payload, practice, request_id, *, tokens):
    """Refuse this retirement only. Ending a link requires its own signed review."""
    closed_fields(payload, {"practice_id", "kind", "review_id", "review_revision", "decision", "comparison"})
    if payload["decision"] != "reject":
        raise ApiFault(400, "invalid_request")
    actor = _actor(practice)
    review, saved, duplicate, staying, offices = _load(actor, payload["review_id"], tokens)
    digest = tokens.fingerprint("decline-duplicate-retirement", [_scope(actor), payload])
    subjects = [review.name, duplicate["patient_id"], staying["patient_id"], saved["relationship_work"]]
    if review.state != "pending":
        _visible_route(actor, review, offices, set(), [])
        if review.state == "rejected" and actor.roster_id == review.decider_roster and digest == review.decision_digest:
            return audit.read_event_after(
                practice, review.decision_event, action="decline_duplicate_retirement", subjects=subjects,
            )["receipt"]
        raise ApiFault(409, "stale_revision")

    basis, blocker, affected, edges, _ = _current(practice, duplicate, staying, saved["action"], tokens)
    route = _decision_route(actor, review, offices, affected, edges)
    if (blocker or not _matches_comparison(actor, review, saved, basis, payload, tokens)
            or _work_state(practice, saved) != "open"):
        raise ApiFault(409, "stale_revision")
    parallel = _parallel_reviews(review, route, offices, affected, edges)
    receipt = {"status": "rejected", "review_id": review.name}
    event = audit.record_event(
        actor, action="decline_duplicate_retirement", request_id=request_id, subjects=subjects,
        reason_code="retirement_declined",
        after={"receipt": receipt, "basis": basis, "route": route.mode, "roster": route.roster_evidence,
               "superseded_reviews": list(parallel)},
    )
    for name, (owner, mode) in parallel.items():
        frappe.db.set_value(REVIEW, name, {
            "state": "superseded", "revision": uuid4().hex, "decision_event": event,
            "owner_roster": owner, "route": mode,
        })
    _resolve_pair_work(actor, saved, request_id)
    _finish(review, actor, route, "rejected", digest, event)
    return receipt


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
        if review.state == "approved" and actor.roster_id == review.decider_roster and digest == review.decision_digest:
            return audit.read_event_after(
                practice, review.decision_event, action="retire_duplicate", subjects=subjects,
            )["receipt"]
        raise ApiFault(409, "stale_revision")

    basis, blocker, affected, edges, source = _current(practice, duplicate, staying, action, tokens)
    route = _decision_route(actor, review, offices, affected, edges)
    state = _work_state(practice, saved)
    if not state:
        return _hold(actor, action, "relationship_review_required", tokens=tokens, request_id=request_id)
    if state != "open":
        raise ApiFault(409, "stale_revision")
    if blocker:
        return _hold(actor, action, blocker, tokens=tokens, request_id=request_id,
                     owner=review.proposer_roster, evidence=source)
    if not _matches_comparison(actor, review, saved, basis, payload, tokens):
        return _hold(actor, action, "stale_revision", tokens=tokens, request_id=request_id, owner=review.proposer_roster)
    work = saved["relationship_work"]

    change = {"active": 0, "deactivated_on": action["effective_on"], "deactivation_reason": "duplicate",
              "reactivated_on": None, "revision_token": uuid4().hex}
    frappe.db.set_value("Registry Patient Role", duplicate["patient_id"], change)
    handoff = gateway_handoff.record_retirement(
        actor, duplicate["patient_id"], staying["patient_id"], review.name, action["effective_on"],
        tokens=tokens, request_id=request_id,
    )
    receipt = {
        "status": "approved", "review_id": review.name, "duplicate_patient_id": duplicate["patient_id"],
        "staying_patient_id": staying["patient_id"], "duplicate_revision": change["revision_token"],
        "staying_revision": staying["revision"], "effective_on": change["deactivated_on"],
        "reason_code": "duplicate", "relationship_work_id": work,
        "duplicate_active": practice_calendar_day(practice) < change["deactivated_on"],
        **({"gateway_handoff_id": handoff} if handoff else {}),
    }
    event = audit.record_event(
        actor, action="retire_duplicate", request_id=request_id, subjects=subjects, reason_code="duplicate",
        before={"active": duplicate["active"], "revision": duplicate["revision"]},
        after={"receipt": receipt, "source_evidence": source, "basis": basis,
               "route": route.mode, "roster": route.roster_evidence},
    )
    _finish(review, actor, route, "approved", digest, event)
    if route.mode == "one_person":
        reviews.create_accountant_notice(review, actor, route, request_id, subject_role=KIND)
    return receipt


def list_reviews(payload, practice, request_id, *, tokens):
    closed_fields(payload, {"practice_id"}, {"after"})
    actor = _actor(practice)

    def project(row):
        _, _, duplicate, staying, offices = _load(actor, row.name, tokens, pending_only=True)
        group = same_person.members(practice, duplicate["party_id"])
        affected, edges = _routing_inputs(practice, duplicate, staying, group)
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
        return owner_links.manager(practice, for_update=for_update), "manager"
    except (frappe.PermissionError, ApiFault):
        pass
    try:
        return authorize_request(practice_id=practice, capability=CAPABILITY, for_update=for_update), "retirement"
    except frappe.PermissionError:
        return authorize_request(
            practice_id=practice, capability=identity_reviews.CAPABILITY, for_update=for_update,
        ), "link"


def list_work(payload, practice, request_id, *, tokens):
    closed_fields(payload, {"practice_id"}, {"after"})
    actor, access = work_reader(practice, for_update=True)
    scope = [*_scope(actor), access]
    filters = {"practice": practice, "state": "open"}
    if access == "link":
        filters["kind"] = "ehr_identity_conflict"
    if "after" in payload:
        after = tokens.open(payload["after"], "duplicate-work-cursor", scope)["after"]
        filters["name"] = [">", opaque_id(after)]
    now = reviews.work_now()
    visible = {"owner_roster": actor.roster_id}
    if access == "manager":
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
