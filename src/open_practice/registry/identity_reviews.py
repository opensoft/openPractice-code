"""Scoped evidence, comparison and named decisions for same-person links."""

from dataclasses import replace
import hmac
import json
from uuid import uuid4

import frappe

from . import audit, effects, guarantor_registration, guarantors, owner_links, patients, reviews, same_person, split_reviews
from .authority import OwnReviewRoute, route_own_review
from .frappe_context import authorize_request
from .transport import ApiFault, closed_fields, opaque_id


CAPABILITY = "patient.identity.link"
KIND = "same_person_link"
END_KIND = "same_person_end"
KINDS = (KIND, END_KIND)
END_REASONS = {"mistaken", "evidence_retracted"}
REVIEW = "Registry Person Link Review"
EDGE = same_person.EDGE


def _load(practice, review_id, kind):
    row = frappe.db.get_value(
        REVIEW, {"practice": practice, "name": opaque_id(review_id)}, "*", as_dict=True, for_update=True,
    )
    if not row or (row.kind or KIND) != kind:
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
    return components, parties, patients, display_offices


def _route(practice, proposer_id, group, readable):
    roster = reviews.authority_roster(practice, None, may_act=lambda grant: grant.capability == CAPABILITY)
    roster = [member if member.kind == "agent" or member.roster_id in readable else replace(member, act_role=None)
              for member in roster]
    proposer = next((member for member in roster
                     if member.roster_id == proposer_id and member.kind == "human" and member.act_role), None)
    if not proposer:
        raise ApiFault(409, "action_held")
    proposer_parties = same_person.protected_members(practice, proposer.party_id)
    own_record = bool(proposer_parties & group)
    related = (proposer_parties | group) if own_record else proposer_parties
    route = route_own_review(proposer, roster, proposer_parties=related, excluded_parties=group)
    if own_record or route.mode == "independent":
        return route
    return OwnReviewRoute("awaiting_independent_reviewer", proposer.roster_id, None, route.roster_evidence)


def _basis(tokens, components, parties, patients, sides, edge):
    snapshot = {
        "components": [sorted(component) for component in components],
        "parties": [[row.name, str(row.modified)] for row in parties],
        "patients": patients,
        "comparison": sides,
    }
    if edge:
        snapshot["ending_edge"] = [edge.name, edge.revision, str(edge.ended_at)]
    return tokens.fingerprint("same-person-review-basis", snapshot)


def _active_edge(practice, pair):
    return frappe.db.get_value(
        EDGE, {"practice": practice, "party_a": pair[0], "party_b": pair[1], "ended_at": ["is", "not set"]},
        "name", for_update=True,
    )


def _actor(practice):
    return authorize_request(practice_id=practice, capability=CAPABILITY, for_update=True)


def _ending_edge(practice, edge_id):
    edge = frappe.db.get_value(EDGE, {"practice": practice, "name": opaque_id(edge_id)},
                               "*", as_dict=True, for_update=True)
    if not edge:
        raise ApiFault(404, "not_found")
    return edge


def seal_selection(actor, tokens, kind, **record):
    scope = _comparison_scope(actor)
    return {
        "identity_selection": tokens.seal("identity-selection", scope, {"kind": kind, **record}),
        "identity_selection_key": tokens.fingerprint("identity-selection-key", [*scope, record["party"]]),
    }


def _selected_party(actor, tokens, day, selection):
    chosen = tokens.open(selection, "identity-selection", _comparison_scope(actor))
    practice, office = actor.practice_id, chosen["office"]
    authorize_request(practice_id=practice, capability="patient.search", office_id=office, for_update=True)
    if chosen["kind"] == "patient":
        authorize_request(practice_id=practice, capability="patient.read", office_id=office, for_update=True)
        patient = patients.get_patient(practice, chosen["patient_id"])
        current = [patient["party_id"], patient["office_id"], patient["revision"]]
        if current != [chosen["party"], office, chosen["revision"]]:
            raise ApiFault(409, "refresh_search")
    else:
        authorize_request(practice_id=practice, capability=guarantors.READ_CAPABILITY, office_id=office, for_update=True)
        matches = guarantor_registration.candidates(
            practice, [office], chosen["identity"], day, party_id=chosen["party"], limit=1,
        )
        if not matches or str(matches[0].modified) != chosen["revision"]:
            raise ApiFault(409, "refresh_search")
    return chosen["party"]


def _proposal(actor, kind, action, tokens, day):
    if kind == END_KIND:
        closed_fields(action, {"edge_id", "expected_revision", "reason_code", "source_ref"})
        reason = opaque_id(action["reason_code"])
        if reason not in END_REASONS:
            raise ApiFault(400, "invalid_request")
        edge = _ending_edge(actor.practice_id, action["edge_id"])
        return {
            "party_ids": [edge.party_a, edge.party_b], "edge_id": edge.name, "reason_code": reason,
            "expected_revision": opaque_id(action["expected_revision"]), "source_ref": opaque_id(action["source_ref"]),
        }, edge
    field = "selections" if isinstance(action, dict) and "selections" in action else "party_ids"
    closed_fields(action, {field, "source_ref"})
    values = action[field]
    if not isinstance(values, list) or len(values) != 2:
        raise ApiFault(400, "invalid_request")
    pair = sorted(
        _selected_party(actor, tokens, day, value) if field == "selections" else opaque_id(value)
        for value in values
    )
    if pair[0] == pair[1]:
        raise ApiFault(400, "invalid_request")
    return {"party_ids": pair, "source_ref": opaque_id(action["source_ref"])}, None


def _authority_group(practice, pair):
    return same_person.protected_members(practice, pair[0]) | same_person.protected_members(practice, pair[1])


def open_review(payload, practice, request_id, *, tokens, key, day):
    closed_fields(payload, {"practice_id", "kind", "proposed_action"})
    actor = _actor(practice)
    kind = payload["kind"]
    proposal, edge = _proposal(actor, kind, payload["proposed_action"], tokens, day)
    pair = proposal["party_ids"]
    purpose = "same-person-end-review" if edge else "same-person-review"
    name = tokens.fingerprint(purpose, [practice, actor.roster_id, opaque_id(key)])
    digest = tokens.fingerprint("same-person-proposal", proposal)
    existing = frappe.db.get_value(REVIEW, name, "*", as_dict=True, for_update=True)
    if existing:
        if not hmac.compare_digest(existing.intent_digest, digest):
            raise ApiFault(409, "idempotency_conflict")
        _comparison(existing, actor, tokens)
        return reviews.review_summary(existing)
    components, parties, patients, offices = _subject_rows(practice, pair)
    readable = reviews.readable_roster(practice, offices)
    if actor.roster_id not in readable:
        raise ApiFault(404, "not_found")
    if edge and (edge.ended_at or edge.revision != proposal["expected_revision"]):
        raise ApiFault(409, "stale_revision")
    if not edge and _active_edge(practice, pair):
        raise ApiFault(409, "link_already_active")
    route = _route(practice, actor.roster_id, _authority_group(practice, pair), readable)
    sides = [_party_side(practice, row, patients) for row in parties]
    event_id = audit.record_event(
        actor, action="open_" + kind, request_id=request_id, subjects=[name, *pair],
        after={"proposal": proposal, "basis": _basis(tokens, components, parties, patients, sides, edge)},
    )
    item = frappe.get_doc({
        "doctype": REVIEW, "practice": practice, "party_a": pair[0], "party_b": pair[1], "kind": kind,
        "proposer_roster": actor.roster_id, "owner_roster": route.owner, "state": "pending", "route": route.mode,
        "revision": uuid4().hex, "due_at": reviews.review_due(), "proposal_event": event_id, "intent_digest": digest,
    }).insert(ignore_permissions=True, set_name=name)
    return reviews.review_summary(item)


def _visible_route(review, actor, offices):
    pair = (review.party_a, review.party_b)
    readable = reviews.readable_roster(review.practice, offices)
    if actor.roster_id not in readable:
        raise ApiFault(404, "not_found")
    route = None
    if review.state == "pending":
        route = _route(review.practice, review.proposer_roster, _authority_group(review.practice, pair), readable)
    if actor.roster_id not in {review.proposer_roster, route.owner if route else review.decider_roster}:
        raise ApiFault(404, "not_found")
    return route


def _comparison(review, actor, tokens):
    pair = (review.party_a, review.party_b)
    kind = review.kind or KIND
    components, parties, patients, offices = _subject_rows(review.practice, pair)
    route = _visible_route(review, actor, offices)
    saved = audit.read_event_after(
        review.practice, review.proposal_event, action="open_" + kind, subjects=[review.name, *pair],
    )
    proposal = saved["proposal"]
    if not hmac.compare_digest(review.intent_digest, tokens.fingerprint("same-person-proposal", proposal)):
        raise audit.AuditUnavailable("Same-person link evidence did not verify.")
    sides = [_party_side(review.practice, row, patients) for row in parties]
    edge = _ending_edge(review.practice, proposal["edge_id"]) if kind == END_KIND else None
    current = _basis(tokens, components, parties, patients, sides, edge)
    return route, sides, patients, proposal, edge, current, saved["basis"] != current


def _comparison_scope(actor):
    return [actor.practice_id, actor.roster_id, frappe.session.sid]


def _party_side(practice, row, patients):
    role_kinds = []
    if any(patient.party == row.name for patient in patients):
        role_kinds.append("patient")
    if frappe.db.exists("Registry Guarantor Account", {"practice": practice, "party": row.name}):
        role_kinds.append("guarantor")
    if frappe.db.exists("Registry Roster Binding", {
        "practice": practice, "party_id": row.name, "actor_kind": "human", "active": 1,
    }):
        role_kinds.append("staff")
    return {"party_id": row.name, "legal_name": json.loads(row.legal_name_json),
            "birth_date": str(row.birth_date) if row.birth_date else None, "role_kinds": role_kinds}


def _visible_page(payload, actor, tokens, purpose, doctype, filters, project, *, anchor=None):
    scope = [*_comparison_scope(actor), anchor]
    after = tokens.open(payload["after"], purpose, scope)["after"] if "after" in payload else None
    items = []
    while True:
        rows, after = owner_links.page(doctype, filters.copy(), after=after, fields=["*"])
        for row in rows:
            try:
                item = project(row)
            except ApiFault as fault:
                if fault.code not in {"not_found", "action_held"}:
                    raise
                continue
            if len(items) == owner_links.PAGE_SIZE:
                return [item for _, item in items], tokens.seal(purpose, scope, {"after": items[-1][0]})
            items.append((row.name, item))
        if not after:
            return [item for _, item in items], None


def list_reviews(payload, practice, request_id, *, tokens):
    closed_fields(payload, {"practice_id"}, {"after"})
    actor = _actor(practice)

    def project(row):
        if (row.kind or KIND) not in KINDS:
            raise ApiFault(404, "not_found")
        _, _, _, offices = _subject_rows(practice, (row.party_a, row.party_b))
        return {**reviews.review_summary(row, _visible_route(row, actor, offices)), "kind": row.kind or KIND}

    items, cursor = _visible_page(payload, actor, tokens, "identity-review-cursor", REVIEW,
                                  {"practice": practice, "state": "pending"}, project)
    audit.record_event(actor, action="list_identity_reviews", request_id=request_id,
                       subjects=[item["review_id"] for item in items])
    return {"items": items, "next_cursor": cursor}


def list_active_links(payload, practice, request_id, *, tokens):
    closed_fields(payload, {"practice_id", "patient_id"}, {"after"})
    actor = _actor(practice)
    patient_id = opaque_id(payload["patient_id"])
    patient = patients.get_patient(practice, patient_id)
    authorize_request(practice_id=practice, capability="patient.read", office_id=patient["office_id"], for_update=True)
    group = same_person.members(practice, patient["party_id"])

    def project(edge):
        _, parties, roles, offices = _subject_rows(practice, (edge.party_a, edge.party_b))
        if actor.roster_id not in reviews.readable_roster(practice, offices):
            raise ApiFault(404, "not_found")
        return {"edge_id": edge.name, "edge_revision": edge.revision,
                "parties": [_party_side(practice, row, roles) for row in parties]}

    items, cursor = _visible_page(payload, actor, tokens, "active-identity-link-cursor", EDGE, {
        "practice": practice, "party_a": ["in", sorted(group)], "ended_at": ["is", "not set"],
    }, project, anchor=patient_id)
    parties = {party["party_id"] for item in items for party in item["parties"]}
    disclosed_patients = patients.roles_for_parties(practice, parties) if parties else []
    subjects = [patient_id, *(item["edge_id"] for item in items), *sorted(parties), *disclosed_patients]
    audit.record_event(actor, action="list_active_identity_links", request_id=request_id,
                       subjects=list(dict.fromkeys(subjects)))
    return {"items": items, "next_cursor": cursor}


def read_review(payload, practice, request_id, *, tokens):
    closed_fields(payload, {"practice_id", "kind", "review_id"})
    actor = _actor(practice)
    kind = payload["kind"]
    review = _load(practice, payload["review_id"], kind)
    route, sides, patients, proposal, edge, current, stale = _comparison(review, actor, tokens)
    can_decide = bool(route and route.owner == actor.roster_id and route.mode in {"independent", "one_person"}
                      and not stale)
    displayed_patients = [patient.name for patient in patients if patient.party in (review.party_a, review.party_b)]
    audit.record_event(
        actor, action="read_same_person_comparison", request_id=request_id,
        subjects=[review.name, review.party_a, review.party_b, *displayed_patients],
    )
    return {
        **reviews.review_summary(review, route), "can_decide": can_decide,
        "stale_proposal": review.state == "pending" and stale, "source_ref": proposal["source_ref"],
        "parties": sides,
        **({"edge_id": edge.name, "edge_revision": edge.revision, "reason_code": proposal["reason_code"]} if edge else {}),
        "comparison": tokens.seal(kind, _comparison_scope(actor), {
            "review_id": review.name, "revision": review.revision, "basis": current,
        }) if can_decide else None,
    }


def _receipt(review):
    return {**reviews.review_summary(review), "edge_id": review.edge, "edge_revision": review.edge_revision,
            "split_review_id": review.split_review}


def decide_review(payload, practice, request_id, *, tokens):
    closed_fields(payload, {"practice_id", "kind", "review_id", "review_revision", "decision", "comparison"},
                  {"confirmed_evidence"})
    decision = payload["decision"]
    if decision not in ("approve", "reject") or (decision == "approve" and payload.get("confirmed_evidence") is not True):
        raise ApiFault(400, "invalid_request")
    actor = _actor(practice)
    kind = payload["kind"]
    review = _load(practice, payload["review_id"], kind)
    route, _, _, proposal, ending_edge, current, stale = _comparison(review, actor, tokens)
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
    proof = tokens.open(payload["comparison"], kind, _comparison_scope(actor))
    if proof != {"review_id": review.name, "revision": revision, "basis": current}:
        raise ApiFault(409, "stale_revision")
    pair = (review.party_a, review.party_b)
    approving = decision == "approve"
    if approving and not ending_edge and _active_edge(practice, pair):
        raise ApiFault(409, "link_already_active")
    edge = (ending_edge.name if ending_edge else uuid4().hex) if approving else None
    event = audit.record_event(
        actor, action="decide_" + kind, request_id=request_id, subjects=[review.name, *pair, *([edge] if edge else [])],
        after={"decision": decision, "source_ref": proposal["source_ref"], "route": route.mode, "comparison_basis": current,
               "roster": route.roster_evidence},
        reason_code=proposal.get("reason_code", "verified_matching_identity") if approving else "link_declined",
    )
    edge_revision, split_review = None, None
    if approving:
        from .ehr_staff import publishing_group
        if ending_edge:
            # Newly separated components can lose transitive restrictions even
            # while the directly crossing pair is still protected.
            with publishing_group(actor, pair):
                edge_revision, split_review = split_reviews.record_ending(
                    actor, ending_edge, review.name, event, proposal["reason_code"], request_id=request_id,
                )
        else:
            first, second = (same_person.members(practice, party) for party in pair)
            edge_revision = uuid4().hex
            with publishing_group(actor, pair, conflict_tokens=tokens) as targets:
                frappe.get_doc({
                    "doctype": EDGE, "practice": practice, "party_a": pair[0], "party_b": pair[1],
                    "opened_at": reviews.work_now(), "signer": actor.roster_id, "evidence_ref": event,
                    "review": review.name, "revision": edge_revision,
                }).insert(ignore_permissions=True, set_name=edge)
            audit.record_held_work(actor, [(EDGE, edge)], request_id=request_id)
            effects.record_link_effects(
                actor, first, second, event, tokens=tokens, request_id=request_id, targets=targets,
            )
        if route.mode == "one_person":
            reviews.create_accountant_notice(review, actor, route, request_id, subject_role=kind)
    changes = {"state": "approved" if approving else "rejected", "route": route.mode, "owner_roster": route.owner,
               "revision": uuid4().hex, "decider_roster": actor.roster_id, "decision_digest": signature, "edge": edge,
               "edge_revision": edge_revision, "split_review": split_review}
    frappe.db.set_value(REVIEW, review.name, changes)
    review.update(changes)
    return _receipt(review)
