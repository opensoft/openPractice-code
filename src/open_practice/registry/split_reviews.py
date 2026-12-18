"""Scoped work and independent dispositions after a same-person split."""

import hmac
import json
from contextlib import nullcontext
from uuid import uuid4

import frappe
from frappe.utils import get_system_timezone

from . import audit, charge_reconciliation, effects, owner_links, privacy, reviews, same_person
from .fact_commands import calendar_date, practice_calendar_day
from .frappe_context import authorize_request
from .transport import ApiFault, closed_fields, opaque_id


CAPABILITY = "patient.identity.link"
REVIEW = "Registry Split Review"
KIND = "split_scope"


def _review_owner(actor, parties, work_offices):
    roster = reviews.authority_roster(actor.practice_id, None, may_act=lambda grant: grant.capability == CAPABILITY)
    patient_offices = frappe.get_all("Registry Patient Role", filters={
        "practice": actor.practice_id, "party": ["in", sorted(parties)],
    }, pluck="office")
    readable = reviews.readable_roster(actor.practice_id, set(patient_offices) | set(work_offices))
    conflicts = parties | same_person.protected_members(actor.practice_id, actor.party_id)
    for candidate in roster:
        if (candidate.kind != "human" or not candidate.act_role or not candidate.party_id
                or candidate.roster_id not in readable):
            continue
        if conflicts.isdisjoint(same_person.protected_members(actor.practice_id, candidate.party_id)):
            return candidate.roster_id
    return actor.roster_id


def _affected_registry_work(practice, parties):
    zone = frappe.db.get_value("Registry Practice", practice, "time_zone", for_update=True)
    day = calendar_date(zone or get_system_timezone())
    restrictions, codes = {}, {}
    for party in sorted(parties):
        instructions, _ = privacy.project(practice, party, day)
        if instructions:
            restrictions[party] = [row["version_id"] for row in instructions]
            codes[party] = sorted({code for row in instructions for code in row["values"]["restrictions"]})
    contacts = frappe.get_all(
        privacy.HOLD, filters={"practice": practice, "recipient_party": ["in", sorted(parties)]},
        fields=["name", "office"], order_by="name asc",
    )
    roles = frappe.get_all(
        "Registry Patient Role Hold", filters={"practice": practice, "party": ["in", sorted(parties)], "state": "open"},
        fields=["name", "linked_patient"], order_by="name asc",
    )
    offices = {row.office for row in contacts}
    if roles:
        offices.update(frappe.get_all("Registry Patient Role", filters={
            "practice": practice, "name": ["in", sorted({row.linked_patient for row in roles})],
        }, pluck="office"))
    return {
        "instruction_versions": restrictions, "restriction_codes": codes, "contact_reviews": [row.name for row in contacts],
        "role_holds": [row.name for row in roles], "work_offices": sorted(offices),
    }


def record_ending(actor, edge, review_id, event_id, reason, *, request_id):
    """End one edge and commit all newly separated protections with it."""
    practice = actor.practice_id
    ended_at = reviews.work_now()
    revision = uuid4().hex
    frappe.db.set_value(same_person.EDGE, edge.name, {
        "ended_at": ended_at, "revision": revision, "end_reason": reason,
        "end_signer": actor.roster_id, "end_signer_party": actor.party_id, "end_event": event_id,
    })
    first = same_person.members(practice, edge.party_a)
    second = same_person.members(practice, edge.party_b)
    pairs = same_person.separated_pairs(first, second)
    work = [(same_person.EDGE, edge.name)]
    if not pairs:
        audit.record_held_work(actor, work, request_id=request_id)
        return revision, None
    from . import duplicate_retirement

    affected = _affected_registry_work(practice, first | second)
    affected["retirement_reviews"] = [
        row.name for row in duplicate_retirement.crossing_retirements(practice, first, second)
    ]

    item = frappe.get_doc({
        "doctype": REVIEW, "practice": practice, "edge": edge.name, "ending_review": review_id,
        "owner_roster": _review_owner(actor, first | second, affected["work_offices"]), "due_at": reviews.review_due(),
        "state": "pending", "pair_count": len(pairs), "revision": uuid4().hex,
    }).insert(ignore_permissions=True, set_name=uuid4().hex)
    work.append((REVIEW, item.name))
    for party_a, party_b in pairs:
        pair_id = uuid4().hex
        frappe.get_doc({
            "doctype": same_person.PAIR_PROTECTION, "practice": practice, "split_review": item.name,
            "party_a": party_a, "party_b": party_b, "state": "open", "charge_state": "held",
        }).insert(ignore_permissions=True, set_name=pair_id)
        work.append((same_person.PAIR_PROTECTION, pair_id))
    # Keep the split's affected scopes in the protected record. A reviewer
    # resolves each current effect, including holds added after the ending.
    audit.record_event(
        actor, action="open_split_scope_review", request_id=request_id,
        subjects=[item.name, edge.name, review_id],
        after={"pairs": pairs, "due_at": reviews.format_due_at(item.due_at), "owner_roster": item.owner_roster,
               "affected_registry_work": affected},
    )
    audit.record_held_work(actor, work, request_id=request_id)
    return revision, item.name


def reader(practice, *, for_update=False):
    try:
        return owner_links.manager(practice, for_update=for_update), True
    except (frappe.PermissionError, ApiFault):
        return authorize_request(practice_id=practice, capability=CAPABILITY, for_update=for_update), False


def list_reviews(payload, practice, request_id):
    closed_fields(payload, {"practice_id"}, {"after"})
    actor, manager = reader(practice, for_update=True)
    filters = {"practice": practice, "state": "pending"}
    if "after" in payload:
        filters["name"] = [">", opaque_id(payload["after"])]
    now = reviews.work_now()
    visible = {"owner_roster": actor.roster_id}
    if manager:
        visible["due_at"] = ["<", now]
    rows = frappe.get_all(
        REVIEW, filters=filters, or_filters=visible,
        fields=["name", "state", "due_at", "owner_roster", "pair_count"], order_by="name asc", limit_page_length=26,
    )
    items = [{
        "review_id": row.name, "status": row.state, "owner_roster": row.owner_roster,
        "due_at": reviews.format_due_at(row.due_at), "past_due": row.due_at < now, "pair_count": row.pair_count,
    } for row in rows[:25]]
    audit.record_event(actor, action="read_split_scope_queue", request_id=request_id,
                       subjects=[item["review_id"] for item in items])
    return {"items": items, "next_cursor": rows[24].name if len(rows) > 25 else None}


def _load(actor, review_id):
    practice = actor.practice_id
    case = frappe.db.get_value(
        REVIEW, {"name": opaque_id(review_id), "practice": practice}, "*", as_dict=True, for_update=True,
    )
    if not case:
        raise ApiFault(404, "not_found")
    ending = frappe.db.get_value(
        same_person.EDGE, {"practice": practice, "name": case.edge},
        ["end_signer", "end_signer_party", "ended_at"], as_dict=True, for_update=True,
    )
    if not ending or not ending.ended_at or not ending.end_signer:
        raise audit.AuditUnavailable("The signed ending for this split is unavailable.")
    ending_party = ending.end_signer_party or frappe.db.get_value(
        "Registry Roster Binding", {"practice": practice, "name": ending.end_signer}, "party_id", for_update=True,
    )
    if not ending_party:
        raise audit.AuditUnavailable("The ending signer's identity is unavailable.")
    conflicts = same_person.protected_members(practice, actor.party_id)
    if actor.roster_id == ending.end_signer or ending_party in conflicts:
        raise ApiFault(409, "action_held")
    return case, conflicts


def _pair_rows(case, *, pair_id=None):
    filters = {"practice": case.practice, "split_review": case.name}
    if pair_id is not None:
        filters["name"] = opaque_id(pair_id)
    return frappe.db.get_values(
        same_person.PAIR_PROTECTION, filters, "*", order_by="name asc", as_dict=True, for_update=True,
    )


def _authorize_offices(practice, offices):
    if not offices:
        return
    try:
        authorize_request(practice_id=practice, capability="patient.read", for_update=True)
    except frappe.PermissionError:
        for office in sorted(offices):
            try:
                authorize_request(practice_id=practice, capability="patient.read", office_id=office, for_update=True)
            except frappe.PermissionError:
                raise ApiFault(404, "not_found") from None


def _pair_parties(actor, pair, conflicts):
    parties = {pair.party_a, pair.party_b}
    if not parties.isdisjoint(conflicts):
        raise ApiFault(409, "action_held")
    patients = frappe.db.get_values(
        "Registry Patient Role", {"practice": actor.practice_id, "party": ["in", sorted(parties)]},
        ["name", "party", "office", "active", "revision_token"],
        order_by="name asc", as_dict=True, for_update=True,
    )
    _authorize_offices(actor.practice_id, {row.office for row in patients})
    return parties, patients


def _case_revision(case, tokens):
    return case.revision or tokens.fingerprint("split-scope-revision", [case.name, str(case.modified)])


def _summary(case, tokens):
    return {"review_id": case.name, "review_revision": _case_revision(case, tokens), "status": case.state}


def _pair_summary(pair):
    return {"pair_id": pair.name, "party_ids": [pair.party_a, pair.party_b],
            "state": pair.state, "charge_state": pair.charge_state or "held"}


def _pair_comparison(actor, case, pair, parties, patients, tokens):
    rows = frappe.db.get_values(
        "Registry Party", {"practice": actor.practice_id, "kind": "person", "name": ["in", sorted(parties)]},
        ["name", "legal_name_json", "birth_date", "modified"],
        order_by="name asc", as_dict=True, for_update=True,
    )
    if {row.name for row in rows} != parties:
        raise ApiFault(409, "action_held")
    details = [{"party_id": row.name, "legal_name": json.loads(row.legal_name_json),
                "birth_date": str(row.birth_date) if row.birth_date else None} for row in rows]
    affected = _affected_registry_work(case.practice, parties)
    _authorize_offices(actor.practice_id, affected["work_offices"])
    from . import duplicate_retirement

    retirements = duplicate_retirement.crossing_retirements(case.practice, {pair.party_a}, {pair.party_b})
    affected["retirement_work"] = [
        duplicate_retirement.split_retirement(review, patients, tokens) for review in retirements
    ]
    affected["charge_work"], history = charge_reconciliation.pair_work(case.practice, patients)
    if history is not None:
        affected["charge_history_status"] = history
    basis = tokens.fingerprint("split-pair-basis", {
        "scope": _pair_summary(pair), "review_revision": _case_revision(case, tokens),
        "parties": [[row.name, str(row.modified)] for row in rows],
        "patients": patients, "affected": affected,
        "active": [sorted(same_person.members(case.practice, party)) for party in sorted(parties)],
        "protected": [sorted(same_person.protected_members(case.practice, party)) for party in sorted(parties)],
    })
    return details, affected, basis


def _session_scope(actor):
    return [actor.practice_id, actor.roster_id, frappe.session.sid]


def read_review(payload, practice, request_id, *, tokens):
    closed_fields(payload, {"practice_id", "kind", "review_id"}, {"pair_id"})
    actor = authorize_request(practice_id=practice, capability=CAPABILITY, for_update=True)
    case, conflicts = _load(actor, payload["review_id"])
    if "pair_id" not in payload:
        pairs = []
        for row in _pair_rows(case):
            try:
                _pair_parties(actor, row, conflicts)
            except ApiFault as fault:
                if fault.status not in (404, 409):
                    raise
            else:
                pairs.append(_pair_summary(row))
        if not pairs:
            raise ApiFault(404, "not_found")
        audit.record_event(actor, action="read_split_pairs", request_id=request_id,
                           subjects=[case.name, *(pair["pair_id"] for pair in pairs)])
        return {**_summary(case, tokens), "pairs": pairs}

    rows = _pair_rows(case, pair_id=payload["pair_id"])
    if not rows:
        raise ApiFault(404, "not_found")
    pair, = rows
    parties, patients = _pair_parties(actor, pair, conflicts)
    details, affected, basis = _pair_comparison(actor, case, pair, parties, patients, tokens)
    audit.record_event(
        actor, action="read_split_pair_comparison", request_id=request_id,
        subjects=[case.name, pair.name, *sorted(parties), *(patient.name for patient in patients)],
    )
    can_decide = case.state == "pending" and pair.state == "open"
    return {
        **_summary(case, tokens), **_pair_summary(pair), "parties": details,
        "affected_work": {"contact_work": affected["contact_reviews"], "role_work": affected["role_holds"],
                          "charge_work": affected["charge_work"], "retirement_work": affected["retirement_work"]},
        "charge_history_status": affected.get("charge_history_status"),
        "restriction_codes": affected["restriction_codes"],
        "can_decide": can_decide,
        "comparison": tokens.seal(KIND, _session_scope(actor), {
            "review_id": case.name, "pair_id": pair.name, "basis": basis,
        }) if can_decide else None,
    }


def _check_retirements(entries, retirements):
    if not isinstance(entries, list):
        raise ApiFault(400, "invalid_request")
    reviewed = []
    for entry in entries:
        closed_fields(entry, {"review_id", "decision"})
        if entry["decision"] != "preserve_and_recheck":
            raise ApiFault(400, "invalid_request")
        reviewed.append(opaque_id(entry["review_id"]))
    if sorted(reviewed) != sorted(item["review_id"] for item in retirements):
        raise ApiFault(409, "incomplete_disposition")


def _disposition(payload, affected):
    supplied = payload["dispositions"]
    closed_fields(supplied, {"contact_work", "role_work", "restriction_policy",
                            "contact_policy", "role_policy", "charge_policy"}, {"charge_work", "retirement_work"})
    _check_retirements(supplied.get("retirement_work", []), affected.get("retirement_work", []))
    releasing = payload["decision"] == "release"
    policy = "apply_remaining" if releasing else "retain"
    charge_policy = supplied["charge_policy"]
    if (supplied["restriction_policy"] != policy or supplied["contact_policy"] != "keep_for_recheck"
            or supplied["role_policy"] != "recheck_registration"
            or charge_policy not in (("retain", "return_for_finalization") if releasing else ("retain",))
            or (charge_policy == "return_for_finalization" and not affected["charge_work"])):
        raise ApiFault(400, "invalid_request")
    for field, ids in (("contact_work", affected["contact_reviews"]), ("role_work", affected["role_holds"]),
                       ("charge_work", affected["charge_work"])):
        values = supplied.get(field, [])
        if not isinstance(values, list):
            raise ApiFault(400, "invalid_request")
        references = sorted(opaque_id(value) for value in values)
        if references != ids:
            raise ApiFault(409, "incomplete_disposition")
    if charge_policy == "return_for_finalization" and affected.get("charge_history_status") not in (None, "ready"):
        raise ApiFault(409, "action_held")
    return supplied


def decide_review(payload, practice, request_id, *, tokens):
    closed_fields(payload, {"practice_id", "kind", "review_id", "pair_id", "review_revision", "comparison",
                            "decision", "reason_code", "dispositions"}, {"evidence_ref", "confirmed_distinct"})
    decision = payload["decision"]
    if decision == "release" and payload["reason_code"] == "verified_distinct" and payload.get("confirmed_distinct") is True:
        evidence_ref = opaque_id(payload.get("evidence_ref"))
        state = "released"
    elif (decision == "retain" and payload["reason_code"] == "retain_protection"
          and payload.get("confirmed_distinct", False) is False):
        evidence_ref = opaque_id(payload["evidence_ref"]) if "evidence_ref" in payload else None
        state = "retained"
    else:
        raise ApiFault(400, "invalid_request")
    actor = authorize_request(practice_id=practice, capability=CAPABILITY, for_update=True)
    case, conflicts = _load(actor, payload["review_id"])
    rows = _pair_rows(case, pair_id=payload["pair_id"])
    if not rows:
        raise ApiFault(404, "not_found")
    pair, = rows
    parties, patients = _pair_parties(actor, pair, conflicts)
    signature = tokens.fingerprint("split-pair-decision", payload)
    subjects = [case.name, pair.name, pair.party_a, pair.party_b]
    if pair.state != "open":
        if pair.signer == actor.roster_id and hmac.compare_digest(pair.decision_digest or "", signature):
            return audit.read_event_after(
                practice, pair.decision_event, action="decide_split_pair", subjects=subjects,
            )["receipt"]
        raise ApiFault(409, "stale_revision")
    if case.state != "pending" or opaque_id(payload["review_revision"]) != _case_revision(case, tokens):
        raise ApiFault(409, "stale_revision")
    _, affected, basis = _pair_comparison(actor, case, pair, parties, patients, tokens)
    comparison = tokens.open(payload["comparison"], KIND, _session_scope(actor))
    if comparison != {"review_id": case.name, "pair_id": pair.name, "basis": basis}:
        raise ApiFault(409, "stale_revision")
    dispositions = _disposition(payload, affected)
    remaining = frappe.db.exists(same_person.PAIR_PROTECTION, {
        "practice": practice, "split_review": case.name, "name": ["!=", pair.name], "state": "open",
    })
    receipt = {
        "review_id": case.name, "review_revision": uuid4().hex, "status": "pending" if remaining else "resolved",
        "pair_id": pair.name, "pair_state": state,
        "charge_state": "released" if dispositions["charge_policy"] == "return_for_finalization" else pair.charge_state or "held",
    }
    # Registry release changes only this pair. Existing communication and
    # registration work remains with its owner for a fresh authorization check.
    event_id = audit.record_event(
        actor, action="decide_split_pair", request_id=request_id, subjects=subjects,
        reason_code=payload["reason_code"], after={
            "receipt": receipt, "evidence_ref": evidence_ref, "comparison_basis": basis,
            "instruction_versions": affected["instruction_versions"], "dispositions": dispositions,
            "retirement_work": affected["retirement_work"],
        },
    )
    before = {}
    if state == "released":
        refresh_parties = same_person.members(practice, pair.party_a) | same_person.members(practice, pair.party_b)
        day = practice_calendar_day(practice)
        before = effects.snapshot_flags(practice, refresh_parties, day)
    from .ehr_staff import publishing_group
    # Retention keeps the same effective protection as an open pair.
    with publishing_group(actor, (pair.party_a, pair.party_b)) if state == "released" else nullcontext():
        frappe.db.set_value(same_person.PAIR_PROTECTION, pair.name, {
            "state": state, "signer": actor.roster_id, "decision_event": event_id, "decision_digest": signature,
            "charge_state": receipt["charge_state"],
        })
    if receipt["charge_state"] == "released":
        charge_reconciliation.release_pair_work(actor, pair, affected["charge_work"], event_id, request_id=request_id)
    frappe.db.set_value(REVIEW, case.name, {"state": receipt["status"], "revision": receipt["review_revision"]})
    audit.record_held_work(actor, [(REVIEW, case.name), (same_person.PAIR_PROTECTION, pair.name)], request_id=request_id)
    if before:
        after = effects.snapshot_flags(practice, refresh_parties, day)
        effects.record_split_refreshes(actor, before, after, event_id, tokens=tokens, request_id=request_id)
    return receipt
