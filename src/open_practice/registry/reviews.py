"""Own-record review, accountable decision and accountant acknowledgement."""

from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
import hmac
import json
from uuid import uuid4

import frappe

from . import audit, coverage, guarantors, patients, same_person
from .authority import AuthorityMember, route_own_review
from .fact_commands import parse_fact_command
from .transport import ApiFault, closed_fields, opaque_id


CAPABILITY = "patient.coverage.update"
GUARANTOR_PURPOSE = "guarantor_change"
GUARANTOR_REASON = "request_guarantor_change"
COVERAGE_REASON = "request_coverage_change"
FACT_BY_REASON = {GUARANTOR_REASON: "guarantor_assignment", COVERAGE_REASON: "coverage"}
ACCOUNTANT_CAPABILITY = "registry.review.accountant"
ACCOUNTANT_ROLE = "outside_accountant"
REVIEW = "Registry Own Record Review"
NOTICE = "Registry Review Notice"


def work_now():
    return datetime.now(timezone.utc).replace(tzinfo=None)


def review_due():
    # Until a practice work-inbox policy is configured, use a one-day review target.
    return work_now() + timedelta(days=1)


def format_due_at(value):
    return value.isoformat(timespec="seconds") + "Z"


def authority_roster(practice, office, *, may_act=None, practice_grant_first=False):
    may_act = may_act or (lambda grant: grant.capability == CAPABILITY)
    bindings = frappe.db.get_values(
        "Registry Roster Binding", {"practice": practice, "active": 1},
        ["name", "user", "party_id", "actor_kind", "sponsor_roster"],
        as_dict=True, order_by="name asc", for_update=True,
    )
    if not bindings:
        return []
    grants = frappe.db.get_values(
        "Registry Staff Grant", {"roster_binding": ["in", [row.name for row in bindings]], "active": 1},
        ["roster_binding", "role", "office", "capability"], order_by="name asc", as_dict=True, for_update=True,
    )
    enabled = {row[0] for row in frappe.db.get_values(
        "User", {"name": ["in", list({row.user for row in bindings})], "enabled": 1}, "name", for_update=True,
    )}
    by_binding = defaultdict(list)
    for grant in grants:
        by_binding[grant.roster_binding].append(grant)
    occurrences = Counter(row.user for row in bindings)
    parties = Counter(row.party_id for row in bindings if row.actor_kind == 'human')
    roster = []
    for row in bindings:
        recipes = by_binding[row.name]
        allowed = [grant for grant in recipes if not grant.office or grant.office == office]
        if practice_grant_first:
            allowed.sort(key=lambda grant: bool(grant.office))
        # Human authorization also requires a unique active binding and account.
        can_act = row.actor_kind == "agent" or (row.user in enabled and occurrences[row.user] == 1)
        selected = next((grant for grant in allowed if may_act(grant)), None) if can_act else None
        roles = tuple(sorted({grant.role for grant in recipes}))
        accountant = (
            row.actor_kind == "human" and can_act and row.party_id and parties[row.party_id] == 1
            and roles == (ACCOUNTANT_ROLE,) and any(grant.capability == ACCOUNTANT_CAPABILITY for grant in allowed)
            and same_person.protected_members(practice, row.party_id).isdisjoint(parties.keys() - {row.party_id})
        )
        roster.append(AuthorityMember(
            row.name, row.party_id if row.actor_kind == "human" else None, row.actor_kind, roles,
            act_role=selected.role if selected else None, accountant=accountant, sponsor=row.sponsor_roster,
            act_office=(selected.office or None) if selected else None,
        ))
    return roster


def readable_roster(practice, offices):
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


def capability(purpose):
    return guarantors.CAPABILITY if purpose == GUARANTOR_PURPOSE else CAPABILITY


def _route(practice, office, proposer_id, subject_party, *, proposer_role, proposer_office, scope=None):
    if scope is not None:
        roster = authority_roster(practice, office, may_act=lambda grant: grant.capability == guarantors.CAPABILITY,
                                  practice_grant_first=True)
        affected = guarantors.affected_parties(practice, scope)
    else:
        # The review API resolves a practice-wide grant before an office grant.
        roster = authority_roster(practice, office, practice_grant_first=True)
        affected = same_person.protected_members(practice, subject_party)
    proposer = next((member for member in roster if member.roster_id == proposer_id), None)
    if (not proposer or proposer.kind != "human" or proposer.party_id not in affected or not proposer.act_role
            or proposer.act_role != proposer_role or proposer.act_office != proposer_office):
        raise ApiFault(409, "action_held")
    if scope is None:
        return route_own_review(proposer, roster, proposer_parties=affected)
    return route_own_review(proposer, roster, proposer_parties=same_person.protected_members(practice, proposer.party_id),
                            excluded_parties=affected)


def _get(practice, review_id, *, purpose=None):
    review = frappe.db.get_value(
        REVIEW, {"practice": practice, "name": opaque_id(review_id)}, "*", as_dict=True, for_update=True,
    )
    if not review or (review.purpose or None) != purpose:
        raise ApiFault(404, "not_found")
    return review


def _subject(review):
    patient = patients.get_patient(review.practice, review.patient)
    if patient["party_id"] != review.subject_party or patient["office_id"] != review.office:
        raise ApiFault(409, "stale_revision")
    return patient


def review_summary(review, route=None):
    return {
        "review_id": review.name, "review_revision": review.revision, "status": review.state,
        "route": route.mode if route else review.route,
        "owner_roster": route.owner if route else review.owner_roster,
        "due_at": format_due_at(review.due_at),
        "past_due": review.state == "pending" and work_now() > review.due_at,
    }


def parse_proposal(payload):
    closed_fields(payload, {"practice_id", "kind", "proposed_action", "reason_code"})
    reason = payload["reason_code"]
    if payload["kind"] != "own_record" or not isinstance(reason, str) or reason not in FACT_BY_REASON:
        raise ApiFault(400, "invalid_request")
    proposed = payload["proposed_action"]
    if not isinstance(proposed, dict) or "practice_id" in proposed:
        raise ApiFault(400, "invalid_request")
    command = parse_fact_command({**proposed, "practice_id": payload["practice_id"]})
    if command["fact_kind"] != FACT_BY_REASON[reason]:
        raise ApiFault(400, "invalid_request")
    return proposed, command


def open_review(patient, actor, proposed, command, *, tokens, key, request_id, today=None):
    if not patient["active"]:
        raise ApiFault(409, "action_held")
    is_guarantor = command["fact_kind"] == "guarantor_assignment"
    purpose = GUARANTOR_PURPOSE if is_guarantor else None
    if not is_guarantor and actor.party_id not in same_person.protected_members(patient["practice_id"], patient["party_id"]):
        raise ApiFault(409, "action_held")
    practice, patient_id, office = patient["practice_id"], patient["patient_id"], patient["office_id"]
    name = tokens.fingerprint("own-review-key", [practice, actor.roster_id, opaque_id(key)])
    intent = tokens.fingerprint("own-review-proposal", proposed)
    prior = frappe.db.get_value(REVIEW, {"practice": practice, "name": name}, "*", as_dict=True, for_update=True)
    if prior:
        if ((prior.purpose or None) != purpose or prior.proposer_role != actor.role
                or audit.own_review_offices(practice, [prior])[prior.name] != actor.office_id
                or not hmac.compare_digest(prior.intent_digest, intent)):
            raise ApiFault(409, "idempotency_conflict")
        return review_summary(prior)
    if opaque_id(proposed["expected_revision"]) != patient["revision"]:
        raise ApiFault(409, "stale_revision")
    fact = {key: value for key, value in command.items() if key != "fact_kind"}
    scope = None
    if is_guarantor:
        scope = guarantors.scope_for_review(patient, today, fact)
        route = _route(practice, office, actor.roster_id, patient["party_id"], scope=scope,
                       proposer_role=actor.role, proposer_office=actor.office_id)
        guarantors.validate_review(patient, fact, tokens=tokens)
    else:
        coverage.validate_own_review(patient, fact, actor, tokens)
        route = _route(practice, office, actor.roster_id, patient["party_id"],
                       proposer_role=actor.role, proposer_office=actor.office_id)
    data = {"proposed_action": proposed, "route": route.mode, "subject_role": "patient"}
    if scope is not None:
        data.update(guarantor_scope=scope, proposer_roster=actor.roster_id, proposer_role=actor.role)
        if actor.party_id not in same_person.protected_members(practice, patient["party_id"]):
            data["subject_role"] = "guarantor"
    event_id = audit.record_event(
        actor, action="open_own_record", request_id=request_id, subjects=[name, patient_id, patient["party_id"]],
        reason_code=GUARANTOR_REASON if is_guarantor else COVERAGE_REASON, after=data,
        value_owner=patient_id,
    )
    item = frappe.get_doc({
        "doctype": REVIEW, "practice": practice, "patient": patient_id, "office": office,
        "purpose": purpose,
        "subject_party": patient["party_id"], "proposer_roster": actor.roster_id, "proposer_role": actor.role,
        "owner_roster": route.owner, "route": route.mode, "state": "pending", "due_at": review_due(),
        "proposal_event": event_id, "intent_digest": intent, "revision": uuid4().hex,
    }).insert(ignore_permissions=True, set_name=name)
    return review_summary(item)


def review_actor(practice, review_id, *, authorize, purpose=None):
    review = _get(practice, review_id, purpose=purpose)
    return review, authorize(review.office)


def _proposal_data(review, tokens):
    payload, original_office = audit.read_own_proposal(review)
    proposed = payload["proposed_action"]
    if not hmac.compare_digest(tokens.fingerprint("own-review-proposal", proposed), review.intent_digest):
        raise audit.AuditUnavailable("Registry review proposal failed verification.")
    if (review.purpose == GUARANTOR_PURPOSE) != ("guarantor_scope" in payload):
        raise audit.AuditUnavailable("Registry review purpose failed verification.")
    if review.purpose == GUARANTOR_PURPOSE and (
        payload.get("proposer_roster"), payload.get("proposer_role")
    ) != (review.proposer_roster, review.proposer_role):
        raise audit.AuditUnavailable("Registry review authority failed verification.")
    return {**payload, "proposer_office": original_office}


def _proposal(review, tokens):
    return _proposal_data(review, tokens)["proposed_action"]


def _can_decide(route, actor):
    return route is not None and route.owner == actor.roster_id and route.mode in {"independent", "one_person"}


def list_coverage_reviews(actor, *, after, request_id):
    """Find pending work for this proposer or the current eligible owner."""
    roster = authority_roster(actor.practice_id, actor.office_id, practice_grant_first=True)
    groups = {}
    routes = {}
    for member in roster:
        if member.kind != "human" or not member.act_role or not member.party_id:
            continue
        group = same_person.protected_members(actor.practice_id, member.party_id)
        groups[member.roster_id] = group
        grant = (member.roster_id, member.act_role, member.act_office)
        routes[grant] = route_own_review(member, roster, proposer_parties=group)
    visible_proposers = {actor.roster_id}
    visible_proposers.update(grant[0] for grant, route in routes.items() if route.owner == actor.roster_id)
    filters = {
        "practice": actor.practice_id, "office": actor.office_id, "state": "pending",
        "purpose": ["is", "not set"],
        "proposer_roster": ["in", sorted(visible_proposers)],
    }
    if after is not None:
        filters["name"] = [">", opaque_id(after)]
    records = frappe.get_all(
        REVIEW, filters=filters,
        fields=["name", "state", "due_at", "proposer_roster", "proposer_role", "subject_party", "patient",
                "office", "proposal_event"],
        order_by="name asc", limit_page_length=26,
    )
    offices = audit.own_review_offices(actor.practice_id, records[:25])
    items = []
    for row in records[:25]:
        route = None
        if row.subject_party in groups.get(row.proposer_roster, ()):
            route = routes.get((row.proposer_roster, row.proposer_role, offices[row.name]))
        if row.proposer_roster != actor.roster_id and not _can_decide(route, actor):
            continue
        items.append({
            "review_id": row.name, "route": route.mode if route else "awaiting_independent_reviewer",
            "can_decide": _can_decide(route, actor), "status": row.state,
            "due_at": format_due_at(row.due_at), "past_due": work_now() > row.due_at,
        })
    audit.record_event(
        actor, action="list_coverage_reviews", request_id=request_id, subjects=[row["review_id"] for row in items],
    )
    return {"items": items, "next_cursor": records[24].name if len(records) > 25 else None}


def guarantor_queue_item(review, actor, tokens, today):
    data = _proposal_data(review, tokens)
    route = _route(review.practice, review.office, review.proposer_roster, review.subject_party,
                   scope=data["guarantor_scope"], proposer_role=review.proposer_role,
                   proposer_office=data["proposer_office"])
    if actor.roster_id != review.proposer_roster and not _can_decide(route, actor):
        raise ApiFault(404, "not_found")
    patient = _subject(review)
    stale = _proposal_is_stale(review, patient, data, today)
    return {**review_summary(review, route), "can_decide": _can_decide(route, actor) and not stale}


def _masked_proposal(practice, proposed):
    result = {key: proposed[key] for key in ("action", "effective_on", "effective_through") if key in proposed}
    values = proposed.get("values")
    if values:
        payer = coverage.payer_organizations(practice, {values["payer_party_id"]})
        result["values"] = {
            "payer_name": payer[0]["name"] if payer else None,
            "priority": values["priority"], "member_id_suffix": values["member_id"][-4:]
            if len(values["member_id"]) > 4 else None,
        }
    return result


def _guarantor_proposal(proposed, scope):
    values = proposed["values"]
    name = scope.get("incoming_name")
    if "new_guarantor" in values:
        name = values["new_guarantor"]["legal_name"]
    return {
        "action": proposed["action"], "effective_on": proposed["effective_on"],
        "values": {"relationship": values["relationship"], "guarantor_name": name},
    }


def _command(review, proposed):
    return parse_proposal({
        "practice_id": review.practice, "kind": "own_record", "proposed_action": proposed,
        "reason_code": GUARANTOR_REASON if review.purpose == GUARANTOR_PURPOSE else COVERAGE_REASON,
    })[1]


def _proposal_is_stale(review, patient, data, today):
    proposed = data["proposed_action"]
    if proposed["expected_revision"] != patient["revision"] or not patient["active"]:
        return True
    if review.purpose == GUARANTOR_PURPOSE:
        return guarantors.scope_for_review(patient, today, _command(review, proposed)) != data["guarantor_scope"]
    return False


def read_review(review, actor, *, tokens, request_id, today=None):
    patient = _subject(review)
    data = _proposal_data(review, tokens)
    scope = data.get("guarantor_scope")
    route = None
    if review.state == "pending":
        route = _route(review.practice, review.office, review.proposer_roster, review.subject_party, scope=scope,
                       proposer_role=review.proposer_role, proposer_office=data["proposer_office"])
    owner = route.owner if route else review.owner_roster
    if actor.roster_id not in {review.proposer_roster, owner, review.decider_roster}:
        raise ApiFault(404, "not_found")
    proposed = data["proposed_action"]
    subjects = [review.name, patient["patient_id"], patient["party_id"]]
    if scope is not None:
        projection = _guarantor_proposal(proposed, scope)
        party = scope["incoming"]
        if party is not None and scope.get("incoming_name") is not None:
            subjects.extend([party, *patients.roles_for_parties(review.practice, {party})])
    else:
        projection = _masked_proposal(review.practice, proposed)
    audit.record_event(
        actor, action="read_patient", request_id=request_id,
        subjects=list(dict.fromkeys(subjects)), reason_code="own_record_review",
    )
    eligible = _can_decide(route, actor)
    stale = review.state == "pending" and _proposal_is_stale(review, patient, data, today)
    return {
        **review_summary(review, route), "can_decide": eligible and not stale, "can_reject": eligible,
        "stale_proposal": stale,
        "patient_legal_name": patient["legal_name"], "proposed_action": projection,
    }


def create_accountant_notice(review, actor, route, request_id, *, subject_role="patient"):
    review_field = {
        "owner": "owner_review", "same_person_link": "person_link_review", "same_person_end": "person_link_review",
        "duplicate_retirement": "person_link_review",
    }.get(subject_role, "review")
    notice = frappe.get_doc({
        "doctype": NOTICE, "practice": review.practice,
        review_field: review.name, "office": review.office if review_field == "review" else None,
        "owner_roster": route.accountant, "state": "open", "due_at": review_due(),
        "roster_json": json.dumps(route.roster_evidence, separators=(",", ":")),
    }).insert(ignore_permissions=True, set_name=uuid4().hex)
    audit.record_event(
        actor, action="open_review_notice", request_id=request_id, subjects=[notice.name, route.accountant],
        reason_code="one_person_alternative",
        after={"roster": route.roster_evidence, "staff_role": actor.role, "subject_role": subject_role},
    )


def decide_review(review, actor, *, revision, decision, tokens, request_id, apply_change, today=None):
    if decision not in ("approve", "reject"):
        raise ApiFault(400, "invalid_request")
    revision = opaque_id(revision)
    state = "approved" if decision == "approve" else "rejected"
    patient = _subject(review)
    if review.state != "pending":
        if actor.roster_id not in {review.proposer_roster, review.decider_roster}:
            raise ApiFault(404, "not_found")
        if review.decider_roster == actor.roster_id and review.decision_revision == revision and review.state == state:
            return review_summary(review)
        raise ApiFault(409, "stale_revision")
    if review.revision != revision:
        raise ApiFault(409, "stale_revision")
    data = _proposal_data(review, tokens)
    scope = data.get("guarantor_scope")
    route = _route(review.practice, review.office, review.proposer_roster, review.subject_party, scope=scope,
                   proposer_role=review.proposer_role, proposer_office=data["proposer_office"])
    if actor.roster_id not in {review.proposer_roster, route.owner}:
        raise ApiFault(404, "not_found")
    if actor.roster_id != route.owner or route.mode not in {"independent", "one_person"}:
        raise ApiFault(409, "action_held")
    # Rejection closes the exact review without applying its outdated patient facts.
    if state == "approved" and _proposal_is_stale(review, patient, data, today):
        raise ApiFault(409, "stale_revision")
    subject_role = data["subject_role"]
    if state == "approved":
        apply_change(patient, actor, _command(review, data["proposed_action"]), review_id=review.name)
        if route.mode == "one_person":
            create_accountant_notice(review, actor, route, request_id, subject_role=subject_role)
    return finish_review(review, actor, route, revision, decision, request_id, subject_role=subject_role)


def finish_review(review, actor, route, revision, decision, request_id, *, subject_role="patient"):
    changes = {
        "state": "approved" if decision == "approve" else "rejected",
        "route": route.mode, "owner_roster": route.owner, "decider_roster": actor.roster_id,
        "decision_revision": revision, "revision": uuid4().hex,
    }
    frappe.db.set_value(REVIEW, review.name, changes)
    review.update(changes)
    audit.record_event(
        actor, action="decide_own_record", request_id=request_id,
        subjects=[review.name, review.patient, review.subject_party],
        after={"decision": decision, "route": route.mode, "subject_role": subject_role,
               "proposer_role": review.proposer_role, "roster": route.roster_evidence},
        value_owner=review.patient,
    )
    return review_summary(review)


def _require_accountant(actor):
    if actor.role != ACCOUNTANT_ROLE or not any(
        member.roster_id == actor.roster_id and member.accountant
        for member in authority_roster(actor.practice_id, actor.office_id)
    ):
        raise ApiFault(403, "permission_denied")


def _notice_office(actor):
    return actor.office_id if actor.office_id else ["is", "not set"]


def list_notices(actor, *, after, request_id):
    _require_accountant(actor)
    filters = {
        "practice": actor.practice_id, "office": _notice_office(actor), "owner_roster": actor.roster_id, "state": "open",
    }
    if after is not None:
        filters["name"] = [">", opaque_id(after)]
    rows = frappe.get_all(NOTICE, filters=filters, fields=["name", "state", "due_at", "roster_json", "review"],
                          order_by="name asc", limit_page_length=26)
    review_ids = sorted({row.review for row in rows[:25] if row.review})
    guarantor_reviews = set(frappe.get_all(REVIEW, filters={
        "practice": actor.practice_id, "purpose": GUARANTOR_PURPOSE, "name": ["in", review_ids],
    }, pluck="name")) if review_ids else set()
    items = [{
        "notice_id": row.name, "status": row.state, "due_at": format_due_at(row.due_at),
        "past_due": work_now() > row.due_at, "roster": json.loads(row.roster_json),
        **({"kind": GUARANTOR_PURPOSE} if row.review in guarantor_reviews else {}),
    } for row in rows[:25]]
    audit.record_event(
        actor, action="read_review_notices", request_id=request_id, subjects=[item["notice_id"] for item in items],
    )
    return {"items": items, "next_cursor": rows[24].name if len(rows) > 25 else None}


def acknowledge(actor, notice_id, *, request_id):
    _require_accountant(actor)
    notice = frappe.db.get_value(
        NOTICE, {"practice": actor.practice_id, "office": _notice_office(actor), "name": opaque_id(notice_id),
                 "owner_roster": actor.roster_id},
        ["name", "state"], as_dict=True, for_update=True,
    )
    if not notice:
        raise ApiFault(404, "not_found")
    if notice.state == "open":
        frappe.db.set_value(NOTICE, notice.name, {"state": "acknowledged", "acknowledged_at": work_now()})
        audit.record_event(
            actor, action="acknowledge_review_notice", request_id=request_id, subjects=[notice.name],
            before={"status": "open"}, after={"status": "acknowledged"},
        )
    return {"notice_id": notice.name, "status": "acknowledged"}
