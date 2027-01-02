"""Versioned staff registry API. Protected responses cross the audit boundary."""

from contextlib import suppress
import hashlib
import hmac
import json
from uuid import uuid4

import frappe
from frappe.utils import get_system_timezone

from .. import (
    audit, charge_reconciliation, contacts, coverage, duplicate_retirement, gateway_handoff, guarantor_registration, guarantors, identity_reviews, identity_views,
    hard_delete, lifecycle, lifecycle_reviews, owner_escalations, patients,
    owner_links, owner_notices, owner_reviews, privacy, receipts, relationship_review, reviews, same_person, sessions,
    split_reviews, staff_workspace, subscribers,
)
from ..fact_commands import calendar_date, fact_capability, parse_fact_command, parse_read_date
from ..frappe_context import authorize_request, require_staff_session
from ..tokens import RegistryTokens, canonical_json
from ..transport import ApiFault, closed_fields, opaque_id, request_payload


PAGE_SIZE = 25
DISTINCT_REASONS = {"verified_distinct", "identity_unconfirmed"}
UPDATE_REASONS = {"verified_correction", "recorded_in_error", "patient_reported"}


def _actors(practice, capability, *, for_update=True, required=True):
    try:
        return {None: authorize_request(
            practice_id=practice, capability=capability, for_update=for_update
        )}
    except frappe.PermissionError:
        pass
    offices = frappe.get_all(
        "Registry Office", filters={"practice": practice, "active": 1}, pluck="name", order_by="name asc"
    )
    actors = {}
    for office in offices:
        try:
            actors[office] = authorize_request(
                practice_id=practice, capability=capability, office_id=office, for_update=for_update
            )
        except frappe.PermissionError:
            continue
    if required and not actors:
        raise ApiFault(403, "permission_denied")
    return actors


def _actor_for(actors, office):
    actor = actors.get(None) or actors.get(office)
    if actor is None:
        raise ApiFault(404, "not_found")
    return actor


def _search_scope(practice, actors):
    return [
        practice,
        frappe.session.sid,
        [[office, actor.roster_id, actor.role] for office, actor in actors.items()],
    ]


def _handle_key():
    try:
        return RegistryTokens(audit._master_key())
    except audit.AuditUnavailable:
        raise ApiFault(503, "temporarily_unavailable") from None


def _extend_digest(digest, rows):
    for row in rows:
        digest = hashlib.sha256(
            canonical_json([digest, row["patient_id"], row["party_id"], row["revision"]])
        ).hexdigest()
    return digest


def _extend_guarantor_digest(digest, rows):
    for row in rows:
        digest = hashlib.sha256(canonical_json([
            digest, row.party_id, str(row.modified), row.office_id, row.legal_name_json, str(row.birth_date),
        ])).hexdigest()
    return digest


def _record(actor, action, request_id, subjects, **changes):
    audit.record_event(
        actor, action=action, request_id=request_id, subjects=subjects, **changes
    )


def _practice_day(practice):
    zone = frappe.db.get_value("Registry Practice", practice, "time_zone", for_update=True)
    return calendar_date(zone or get_system_timezone())


def _identity_groups(practice, tokens, request_id, *, patient_readers=None, searchers=None):
    if patient_readers is None:
        patient_readers = _actors(practice, "patient.read", required=False)
    guarantor_readers = _actors(practice, guarantors.READ_CAPABILITY, required=False)
    if searchers is not None:
        patient_readers = identity_views.within_search_scope(patient_readers, searchers)
        guarantor_readers = identity_views.within_search_scope(guarantor_readers, searchers)
    return identity_views.StaffIdentityGroups(
        practice, tokens, _practice_day(practice), patient_readers, guarantor_readers, request_id,
    )


def _search(payload, practice, request_id):
    actors = _actors(practice, "patient.search")
    tokens = _handle_key()
    scope = _search_scope(practice, actors)
    if "cursor" in payload:
        closed_fields(payload, {"practice_id", "cursor"})
        position = tokens.open(payload["cursor"], "cursor", scope)
        identity = position["identity"]
        after = position["after"]
        digest = position["digest"]
        count = position["count"]
        phase = position["phase"]
        if "guarantor_digest" not in position:
            raise ApiFault(409, "refresh_search")
        guarantor_digest = position["guarantor_digest"]
        include_identity_group = position.get("include_identity_group", False)
        include_identity_selection = position.get("include_identity_selection", False)
    else:
        options = {"include_identity_group", "include_identity_selection"}
        closed_fields(payload, {"practice_id", "legal_name", "birth_date"}, options)
        include_identity_group = payload.get("include_identity_group", False)
        include_identity_selection = payload.get("include_identity_selection", False)
        if any(type(payload[field]) is not bool for field in options & payload.keys()):
            raise ApiFault(400, "invalid_request")
        identity = patients.parse_identity(payload["legal_name"], payload["birth_date"])
        after, digest, count, phase = None, "", 0, "patient"
        guarantor_digest = ""
    offices = None if None in actors else list(actors)
    rows = (
        patients.find_candidates(practice, offices, identity, after=after, limit=PAGE_SIZE + 1)
        if phase == "patient" else []
    )
    page = rows[:PAGE_SIZE]
    handle = {
        "identity": identity, "digest": _extend_digest(digest, page), "count": count + len(page),
        "guarantor_digest": guarantor_digest,
    }
    subjects = {}
    result = {"items": []}
    group_seeds = []
    linker = _actors(practice, identity_reviews.CAPABILITY, required=False).get(None) if include_identity_selection else None
    patient_readers = _actors(practice, "patient.read", required=False) if linker else {}
    guarantor_readers = _actors(practice, guarantors.READ_CAPABILITY, required=False) if linker else {}
    for row in page:
        actor = _actor_for(actors, row["office_id"])
        subjects.setdefault(actor, []).extend([row["patient_id"], row["party_id"]])
        candidate = {
            field: row[field] for field in ("patient_id", "legal_name", "birth_date", "active")
        }
        if linker and (None in patient_readers or row["office_id"] in patient_readers):
            candidate.update(identity_reviews.seal_selection(
                linker, tokens, "patient", patient_id=row["patient_id"], party=row["party_id"],
                office=row["office_id"], revision=row["revision"],
            ))
        result["items"].append(candidate)
        group_seeds.append((candidate, row["party_id"]))
    if len(rows) > PAGE_SIZE:
        cursor = {**handle, "after": page[-1]["patient_id"], "phase": "patient"}
    else:
        available = PAGE_SIZE - len(page)
        matches = guarantor_registration.candidates(
            practice, offices, identity, _practice_day(practice),
            after=after if phase == "guarantor" else None, limit=available + 1,
        )
        visible = matches[:available]
        if visible:
            handle["guarantor_digest"] = _extend_guarantor_digest(guarantor_digest, visible)
            result["guarantors"] = [
                guarantor_registration.candidate_view(row, tokens, scope, identity) for row in visible
            ]
            for candidate, row in zip(result["guarantors"], visible, strict=True):
                subjects.setdefault(_actor_for(actors, row.office_id), []).append(row.party_id)
                group_seeds.append((candidate, row.party_id))
                if linker and (None in guarantor_readers or row.office_id in guarantor_readers):
                    candidate.update(identity_reviews.seal_selection(
                        linker, tokens, "guarantor", party=row.party_id,
                        office=row.office_id, revision=str(row.modified), identity=identity,
                    ))
        cursor = None
        if len(matches) > available:
            cursor = {**handle, "after": visible[-1].party_id if visible else None, "phase": "guarantor"}
    if not subjects:
        subjects[next(iter(actors.values()))] = []
    for actor, keys in subjects.items():
        _record(actor, "search_candidates", request_id, keys)
    if include_identity_group and group_seeds:
        groups = _identity_groups(practice, tokens, request_id, searchers=actors)
        for candidate, party in group_seeds:
            group = groups.disclose(party)
            if group is not None:
                candidate.update(party_id=party, identity_group=group)
    if cursor is not None:
        if include_identity_group:
            cursor["include_identity_group"] = True
        if include_identity_selection:
            cursor["include_identity_selection"] = True
        result["next_cursor"] = tokens.seal("cursor", scope, cursor)
    else:
        result["match_check"] = tokens.seal("match", scope, handle)
    return result


def _current_match_set(practice, identity):
    after, count, digest = None, 0, ""
    while True:
        page = patients.find_candidates(practice, None, identity, after=after, limit=PAGE_SIZE)
        count += len(page)
        digest = _extend_digest(digest, page)
        if len(page) < PAGE_SIZE:
            return digest, count
        after = page[-1]["patient_id"]


def _check_guarantor_matches(practice, identity, match, *, new_party):
    """Recheck the complete scoped search under the registration lock."""
    day = _practice_day(practice)
    after, digest, hidden = None, "", False
    while True:
        page = guarantor_registration.candidates(practice, None, identity, day, after=after, limit=PAGE_SIZE)
        digest = _extend_guarantor_digest(digest, page)
        if new_party and not hidden:
            # A reason covers only candidates staff could actually review. Compare
            # the same ordered pages, including a final empty page at exact multiples.
            all_ids = patients.nonpatient_match_ids(practice, identity, after=after, limit=PAGE_SIZE)
            hidden = all_ids != [row.party_id for row in page]
        if len(page) < PAGE_SIZE:
            break
        after = page[-1].party_id
    if "guarantor_digest" not in match or not hmac.compare_digest(match["guarantor_digest"], digest):
        raise ApiFault(409, "refresh_search")
    if hidden:
        raise ApiFault(409, "action_held")
    return bool(digest)


def _read(payload, practice, request_id):
    flags = {"include_history", "include_staff_actions", "include_communication", "include_identity_group"}
    closed_fields(payload, {"practice_id", "patient_id"}, {"as_of", *flags})
    if any(type(payload[flag]) is not bool for flag in flags & payload.keys()):
        raise ApiFault(400, "invalid_request")
    actors = _actors(practice, "patient.read")
    patient = patients.get_patient(practice, opaque_id(payload["patient_id"]))
    actor = _actor_for(actors, patient["office_id"])
    as_of = parse_read_date(payload)
    if as_of is None:
        as_of = _practice_day(practice)
    assignments = guarantors.timeline(patient)
    selected_guarantor = guarantors.effective(patient, assignments, as_of)
    patient["guarantor"] = {key: selected_guarantor[key] for key in ("party_id", "relationship")}
    include_history = payload.get("include_history", False)
    contact_view = contacts.project(patient, as_of=as_of, include_history=include_history)
    current_coverage = coverage.project(patient, as_of=as_of)
    patient.update(contacts=contact_view, coverages=current_coverage, facts_as_of=as_of)
    groups = [*contact_view.values(), current_coverage]
    if include_history:
        patient["coverage_history"] = coverage.project(patient, as_of=as_of, include_history=True)
        patient["lifecycle_history"] = lifecycle.history(patient)
        groups.append(patient["coverage_history"])
        patient["guarantor_history"] = [guarantors.history_view(row) for row in assignments]
        groups.append(patient["guarantor_history"])
    if payload.get("include_communication"):
        communication_actor = authorize_request(
            practice_id=practice, capability=privacy.UPDATE_CAPABILITY,
            office_id=patient["office_id"], for_update=True,
        )
        instructions, history = privacy.project(practice, patient["party_id"], as_of, include_history=include_history)
        patient["communication_instructions"] = instructions
        groups.append(instructions)
        if include_history:
            patient["communication_instruction_history"] = history
            groups.append(history)
        visible = history if include_history else instructions
        _record(
            communication_actor, "read_patient", request_id,
            [patient["patient_id"], patient["party_id"], *(row["version_id"] for row in visible)],
            reason_code="patient_communication",
        )
    if payload.get("include_staff_actions"):
        from ..ehr_staff import publication_alerts
        patient["staff_actions"] = staff_workspace.patient_actions(patient)
        if "as_of" not in payload:
            _include_ehr_work(patient, request_id)
        if alerts := publication_alerts(patient):
            patient["ehr_delivery_alerts"] = alerts
            if any(item["result"] == "hold_rejected" for item in alerts):
                from ..ehr_staff import review_actor
                with suppress(frappe.PermissionError):
                    review_actor(patient)
                    patient["staff_actions"].append("ehr_reassert")
        if {"guarantor_read", "guarantor_communication"}.intersection(patient["staff_actions"]) and "as_of" not in payload:
            patient["guarantor_relationship_id"] = selected_guarantor["version_id"]
        if ({"guarantor_update", "guarantor_review_request"}.intersection(patient["staff_actions"])
                and "as_of" not in payload):
            patient["guarantor_edit"] = guarantors.history_view(assignments[-1]) if assignments else None
        visible_payers = {
            row["values"]["payer_party_id"]
            for row in [*current_coverage, *patient.get("coverage_history", [])]
        }
        can_choose = (
            bool({"coverage_update", "coverage_review_request"}.intersection(patient["staff_actions"]))
            and "as_of" not in payload
        )
        organizations = coverage.payer_organizations(practice, None if can_choose else visible_payers)
        patient["coverage_payer_names"] = {
            row["id"]: row["name"] for row in organizations if row["id"] in visible_payers
        }
        if can_choose:
            patient["coverage_payers"] = organizations
    versions = (fact["version_id"] for group in groups for fact in group)
    disclosed_guarantors = assignments if include_history else [selected_guarantor]
    other_parties = [row["party_id"] for row in disclosed_guarantors if row["relationship"] != "self"]
    coverage_versions = [*current_coverage, *patient.get("coverage_history", [])]
    subscriber_parties = [
        row["values"]["subscriber_party_id"] for row in coverage_versions
        if row["values"]["subscriber"] != "self"
    ]
    current_assignment = [selected_guarantor["version_id"]] if "version_id" in selected_guarantor else []
    editable_assignment = patient.get("guarantor_edit")
    if editable_assignment is not None:
        current_assignment.append(editable_assignment["version_id"])
        if editable_assignment["relationship"] != "self":
            other_parties.append(editable_assignment["party_id"])
    if payload.get("include_staff_actions"):
        patient["guarantor_names"] = guarantors.names(practice, other_parties)
    related_roles = patients.roles_for_parties(
        practice, {*subscriber_parties, *patient.get("guarantor_names", {})},
    )
    _record(actor, "read_patient", request_id, list(dict.fromkeys([
        patient["patient_id"], *other_parties, *subscriber_parties, *current_assignment, *versions, *related_roles,
        *(entry["event_id"] for entry in patient.get("lifecycle_history", [])),
    ])))
    if payload.get("include_identity_group"):
        group = _identity_groups(practice, _handle_key(), request_id, patient_readers=actors).disclose(patient["party_id"])
        if group is not None:
            patient["identity_group"] = group
            if ("staff_actions" in patient and "as_of" not in payload
                    and staff_workspace.can_propose_duplicate_retirement(patient, group)):
                patient["staff_actions"].append("propose_duplicate_retirement")
    return patient


def _current_guarantor(patient, relationship_id):
    assignment = guarantors.effective(patient, guarantors.timeline(patient), _practice_day(patient["practice_id"]))
    if assignment.get("version_id") != relationship_id or assignment["relationship"] == "self":
        raise ApiFault(404, "not_found")
    return assignment


def _read_role_party(payload, practice, request_id):
    closed_fields(payload, {"practice_id", "role_kind", "party_id", "relationship_id"})
    if payload["role_kind"] != "guarantor":
        raise ApiFault(400, "invalid_request")
    party_id = opaque_id(payload["party_id"])
    relationship_id = opaque_id(payload["relationship_id"])
    actors = _actors(practice, guarantors.READ_CAPABILITY)
    dependent_id = frappe.db.get_value(
        guarantors.ASSIGNMENT, {"name": relationship_id, "practice": practice, "guarantor_party": party_id},
        "patient", for_update=True,
    )
    if not dependent_id:
        raise ApiFault(404, "not_found")
    dependent = frappe.db.get_value(
        "Registry Patient Role", {"name": dependent_id, "practice": practice},
        ["office", "party"], as_dict=True, for_update=True,
    )
    if not dependent:
        raise ApiFault(404, "not_found")
    actor = _actor_for(actors, dependent.office)
    subject = {"practice_id": practice, "patient_id": dependent_id, "party_id": dependent.party}
    assignment = _current_guarantor(subject, relationship_id)
    name = frappe.db.get_value(
        "Registry Party", {"name": party_id, "practice": practice, "kind": "person"},
        "legal_name_json", for_update=True,
    )
    if not name:
        raise ApiFault(404, "not_found")
    patient_roles = patients.roles_for_parties(practice, {party_id})
    _record(
        actor, "read_patient" if patient_roles else "read_role_party", request_id,
        [party_id, relationship_id, *patient_roles], reason_code="guarantor_role",
    )
    return {"role_kind": "guarantor", "party_id": party_id, "relationship_id": relationship_id,
            "legal_name": json.loads(name), "relationship": assignment["relationship"],
            "effective_on": assignment["effective_on"]}


def _replay(actor, practice, stored_patient, operation, request_id):
    patient = patients.get_patient(practice, stored_patient)
    if actor.office_id is not None and actor.office_id != patient["office_id"]:
        raise ApiFault(404, "not_found")
    _record(actor, "replay_" + operation, request_id, [stored_patient])
    return {"patient_id": stored_patient, "revision": patient["revision"]}


def _register(payload, practice, request_id):
    closed_fields(
        payload,
        {"practice_id", "office_id", "match_check", "registration_mode", *patients.REQUIRED_FIELDS},
        set(patients.OPTIONAL_FIELDS) | {"distinct_reason_code", "candidate_token", "evidence_ref"},
    )
    office = opaque_id(payload["office_id"])
    actor = authorize_request(
        practice_id=practice, capability="patient.register", office_id=office, for_update=True
    )
    mode = payload["registration_mode"]
    evidence_fields = {"candidate_token", "evidence_ref"}
    if mode == "reuse_party":
        if not evidence_fields <= payload.keys() or "distinct_reason_code" in payload:
            raise ApiFault(400, "invalid_request")
    elif mode != "new_party" or evidence_fields & payload.keys():
        raise ApiFault(400, "invalid_request")
    reason = payload.get("distinct_reason_code")
    if reason is not None and (not isinstance(reason, str) or reason not in DISTINCT_REASONS):
        raise ApiFault(400, "invalid_request")
    data = patients.parse_registration(
        {key: value for key, value in payload.items() if key in patients.DEMOGRAPHICS}
    )
    tokens = _handle_key()
    receipt, intent, stored = receipts.lookup(
        tokens, actor, "register_patient", frappe.request.headers.get("Idempotency-Key"), payload
    )
    if stored:
        return _replay(actor, practice, stored, "register_patient", request_id)
    # Registration must review matches across the practice. A narrower search
    # scope cannot authorize creation or learn whether a hidden match exists.
    reviewer = authorize_request(practice_id=practice, capability="patient.search", for_update=True)
    scope = _search_scope(practice, {None: reviewer})
    match = tokens.open(payload["match_check"], "match", scope)
    if any(data[field] != match["identity"][field] for field in ("match_key", "birth_date")):
        raise ApiFault(409, "refresh_search")
    digest, count = _current_match_set(practice, data)
    if not hmac.compare_digest(match["digest"], digest) or match["count"] != count:
        raise ApiFault(409, "refresh_search")
    has_guarantors = _check_guarantor_matches(practice, data, match, new_party=mode == "new_party")
    if mode == "reuse_party":
        candidate = guarantor_registration.resolve(
            practice, None, _practice_day(practice), tokens, scope, payload["candidate_token"],
        )
        if candidate["identity"] != {field: data[field] for field in ("match_key", "birth_date")}:
            raise ApiFault(409, "refresh_search")
        group = same_person.protected_members(practice, candidate["party"])
        if actor.party_id in group:
            raise ApiFault(409, "action_held")
        evidence_ref = payload["evidence_ref"]
        evidence = guarantor_registration.require_verified(actor, candidate, evidence_ref, tokens)
        hold = same_person.hold_role_creation(actor, candidate["party"], group, tokens=tokens, request_id=request_id)
        if hold is not None:
            return hold
        party = candidate["party"]
        prior_dob = frappe.db.get_value("Registry Party", party, "birth_date", for_update=True)
        patient = patients.reuse_patient_party(practice, office, party, data)
        if prior_dob is None:
            _record(actor, "record_verified_party_birth_date", request_id, [party, evidence_ref],
                    before={"birth_date": None}, after={"birth_date": patient["birth_date"]}, value_owner=party)
        _record(
            actor, "reuse_guarantor_party", request_id,
            [patient["patient_id"], patient["party_id"], evidence_ref],
            after={"patient": patient, "verified_by": evidence.verifier,
                   "verifier_role": evidence.verifier_role, "source_ref": evidence.source_ref},
            value_owner=patient["patient_id"],
        )
    else:
        if (count or has_guarantors) and reason is None:
            raise ApiFault(400, "invalid_request")
        patient = patients.create_patient(practice, office, data)
        _record(actor, "register_party_identity", request_id, [patient["party_id"]],
                after={field: patient[field] for field in ("legal_name", "birth_date")},
                value_owner=patient["party_id"])
        _record(actor, "register_patient", request_id, [patient["patient_id"]], after=patient,
                reason_code=reason, value_owner=patient["patient_id"])
    receipts.record(receipt, intent, patient["patient_id"])
    return patient


def _verify_guarantor(payload, practice, request_id):
    closed_fields(payload, {"practice_id", "office_id", "candidate_token", "method", "source_ref"})
    office = opaque_id(payload["office_id"])
    actor = authorize_request(
        practice_id=practice, capability=guarantor_registration.VERIFY_CAPABILITY,
        office_id=office, for_update=True,
    )
    search_actors = _actors(practice, "patient.search")
    source = opaque_id(payload["source_ref"])
    if payload["method"] != guarantor_registration.VERIFY_METHOD:
        raise ApiFault(400, "invalid_request")
    tokens = _handle_key()
    key = opaque_id(frappe.request.headers.get("Idempotency-Key"))
    evidence_id = tokens.fingerprint("guarantor-verification-key", [practice, actor.roster_id, key])
    intent = tokens.fingerprint("guarantor-verification-intent", payload)
    stored = frappe.db.get_value(
        guarantor_registration.EVIDENCE, evidence_id, "intent_digest", for_update=True,
    )
    if stored:
        if not hmac.compare_digest(stored, intent):
            raise ApiFault(409, "idempotency_conflict")
        _record(actor, "replay_verify_guarantor_match", request_id, [evidence_id])
        return {"evidence_ref": evidence_id}
    candidate = guarantor_registration.resolve(
        practice, None if None in search_actors else search_actors,
        _practice_day(practice), tokens, _search_scope(practice, search_actors), payload["candidate_token"],
    )
    if actor.party_id in same_person.protected_members(practice, candidate["party"]):
        raise ApiFault(409, "action_held")
    verified = guarantor_registration.attest(actor, candidate, source, tokens, evidence_id, intent)
    _record(actor, "verify_guarantor_match", request_id, [candidate["party"], verified.name],
            after={"source_ref": source}, reason_code=verified.method, value_owner=candidate["party"])
    return {"evidence_ref": verified.name}


def _reassert_birth_date(payload, practice, request_id):
    from .. import ehr_staff

    closed_fields(payload, {"practice_id", "patient_id", "link_id", "review_id", "demographic_version"})
    patient = patients.get_patient(practice, opaque_id(payload["patient_id"]))
    actor = ehr_staff.review_actor(patient)
    action = "reassert_ehr_birth_date"
    receipt, intent, stored = receipts.lookup(
        _handle_key(), actor, action, frappe.request.headers.get("Idempotency-Key"), payload
    )
    subjects = [patient["patient_id"], payload["link_id"], payload["review_id"]]
    if stored is not None:
        if stored != patient["patient_id"]:
            raise ApiFault(409, "idempotency_conflict")
        ehr_staff.verify_reassertion(patient, actor, payload)
        _record(actor, "replay_" + action, request_id, subjects)
        return {"status": "queued"}
    ehr_staff.reassert(patient, actor, payload)
    receipts.record(receipt, intent, patient["patient_id"])
    _record(actor, action, request_id, subjects,
            after={"version": payload["demographic_version"]}, reason_code="reassertion_after_hold_rejected")
    return {"status": "queued"}


def _update(payload, practice, request_id):
    closed_fields(
        payload, {"practice_id", "patient_id", "expected_revision", "changes"}, {"reason_code"}
    )
    patient_id = opaque_id(payload["patient_id"])
    revision = opaque_id(payload["expected_revision"])
    changes = patients.parse_changes(payload["changes"])
    actors = _actors(practice, "patient.update")
    current = patients.get_patient(practice, patient_id)
    actor = _actor_for(actors, current["office_id"])
    reason = payload.get("reason_code")
    if reason is not None and (not isinstance(reason, str) or reason not in UPDATE_REASONS):
        raise ApiFault(400, "invalid_request")
    if "birth_date" in changes and reason is None:
        raise ApiFault(400, "invalid_request")
    receipt, intent, stored = receipts.lookup(
        _handle_key(), actor, "update_patient", frappe.request.headers.get("Idempotency-Key"), payload
    )
    if stored:
        return _replay(actor, practice, stored, "update_patient", request_id)

    def write(patient):
        return patients.update_patient(patient, changes, expected_revision=revision)

    updated = _audited_update(current, actor, write, changes, reason, request_id)
    receipts.record(receipt, intent, patient_id)
    return updated


def _audited_update(current, actor, write, changes, reason, request_id, *, correction=None):
    from ..ehr_staff import publishing

    patient_id = current["patient_id"]
    with publishing(current, actor, patient_reported=reason == "patient_reported", correction=correction):
        updated = write(current)
    # Demographic changes do not disclose a dated coverage projection.
    current.pop("coverages", None)
    updated.pop("coverages", None)
    identity_fields = set(patients.IDENTITY_FIELDS) & changes.keys()
    if identity_fields:
        party = current["party_id"]
        _record(actor, "update_party_from_patient", request_id, [party],
                before={field: current[field] for field in identity_fields},
                after={field: updated[field] for field in identity_fields}, reason_code=reason, value_owner=party)
    _record(actor, "update_patient", request_id, [patient_id], before=current, after=updated,
            reason_code=reason, value_owner=patient_id)
    return updated


def _include_ehr_work(patient, request_id):
    from .. import ehr_correction_site, ehr_link_site, ehr_staff

    patient["staff_actions"].extend(ehr_link_site.actions(patient))
    settings = frappe.conf.get("registry_ehr_corrections") or {}
    if patient["office_id"] not in settings.get(patient["practice_id"], {}):
        return
    try:
        reviewer = ehr_staff.review_actor(patient)
    except frappe.PermissionError:
        return
    work = ehr_correction_site.staff_work(patient, reviewer)
    if work:
        _record(reviewer, "list_ehr_corrections", request_id,
                [patient["patient_id"], *(row["work_id"] for row in work)])
        patient["ehr_corrections"] = work
        patient["staff_actions"].append("ehr_correction")


def _decide_ehr_work(payload, practice, request_id):
    from .. import ehr_correction_site, ehr_staff

    patient = patients.get_patient(practice, opaque_id(payload.get("patient_id")))
    actor = ehr_staff.review_actor(patient)

    def edit(current, decider, write, correction):
        return _audited_update(current, decider, write, correction["fields"], "verified_correction",
                               request_id, correction=correction)

    action = "decide_ehr_correction"
    receipt, intent, stored = receipts.lookup(
        _handle_key(), actor, action, frappe.request.headers.get("Idempotency-Key"), payload
    )
    if stored is not None:
        if stored != patient["patient_id"]:
            raise ApiFault(409, "idempotency_conflict")
        result = ehr_correction_site.staff_work(patient, actor, decision=payload, replay=True)
        _record(actor, "replay_" + action, request_id, [stored, payload["work_id"]])
        return result
    result = ehr_correction_site.staff_work(patient, actor, decision=payload, edit=edit)
    receipts.record(receipt, intent, patient["patient_id"])
    _record(actor, action, request_id, [patient["patient_id"], payload["work_id"]],
            reason_code=payload.get("decline_reason", "verified_correction"))
    return result


def _verify_coverage_subscriber(payload, practice, request_id):
    closed_fields(payload, {"practice_id", "patient_id", "expected_revision",
                            "subscriber", "relationship", "source_ref"})
    return _verify_relationship(payload, practice, request_id, "subscriber", subscribers.EVIDENCE)


def _verify_guarantor_assignment(payload, practice, request_id):
    closed_fields(payload, {"practice_id", "patient_id", "expected_revision", "relationship",
                            "effective_on", "party_id", "legal_name", "source_ref"}, {"birth_date", "contact"})
    return _verify_relationship(payload, practice, request_id, "guarantor-assignment", guarantors.EVIDENCE)


def _verify_relationship(payload, practice, request_id, purpose, doctype):
    patient = patients.get_patient(practice, opaque_id(payload["patient_id"]))
    actor = authorize_request(practice_id=practice, capability=guarantor_registration.VERIFY_CAPABILITY,
                              office_id=patient["office_id"], for_update=True)
    authorize_request(practice_id=practice, capability="patient.read",
                      office_id=patient["office_id"], for_update=True)
    source = opaque_id(payload["source_ref"])
    expected = opaque_id(payload["expected_revision"])
    tokens = _handle_key()
    key = opaque_id(frappe.request.headers.get("Idempotency-Key"))
    evidence_id = tokens.fingerprint(purpose + "-verification-key", [practice, actor.roster_id, key])
    intent = tokens.fingerprint(purpose + "-verification-intent", payload)
    action = "verify_coverage_subscriber" if purpose == "subscriber" else "verify_guarantor_assignment"
    saved = frappe.db.get_value(doctype, evidence_id, "intent_digest", for_update=True)
    subjects = [patient["patient_id"], evidence_id]
    if saved:
        if not hmac.compare_digest(saved, intent):
            raise ApiFault(409, "idempotency_conflict")
        _record(actor, "replay_" + action, request_id, subjects)
        return {"evidence_ref": evidence_id}
    if not hmac.compare_digest(expected, patient["revision"]):
        raise ApiFault(409, "stale_revision")
    relationship = payload["relationship"]
    after = {"source_ref": source, "relationship": relationship}
    if purpose == "subscriber":
        checked = subscribers.proposal(patient, actor, relationship, payload["subscriber"])
        after["subscriber"] = checked["projection"]
    else:
        start = parse_read_date({"as_of": payload["effective_on"]})
        details = {key: payload[key] for key in ("party_id", "legal_name", "birth_date", "contact") if key in payload}
        checked = guarantors.verification_proposal(patient, actor, _practice_day(practice), start, relationship, details)
        after["effective_on"] = start
    relationship_review.attest(doctype, purpose, patient, actor, tokens, evidence_id, intent, checked, source)
    if checked["party_id"]:
        subjects.append(checked["party_id"])
    _record(actor, action, request_id, subjects, after=after, value_owner=patient["patient_id"])
    return {"evidence_ref": evidence_id}


def _change_fact(payload, practice, request_id):
    command = parse_fact_command(payload)
    patient_id = opaque_id(payload["patient_id"])
    expected = opaque_id(payload["expected_revision"])
    kind = command["fact_kind"]
    actors = _actors(practice, fact_capability(payload))
    patient = patients.get_patient(practice, patient_id)
    actor = _actor_for(actors, patient["office_id"])
    if (kind in {"coverage", privacy.KIND}
            and patient["party_id"] in same_person.protected_members(practice, actor.party_id)):
        raise ApiFault(409, "action_held")

    relationship_id = command.pop("relationship_id", None)
    recipient = patient["party_id"]
    if relationship_id is not None:
        if not patient["active"]:
            raise ApiFault(404, "not_found")
        recipient = _current_guarantor(patient, relationship_id)["party_id"]
        if recipient in same_person.protected_members(practice, actor.party_id):
            raise ApiFault(409, "action_held")

    tokens = _handle_key()
    saved_name, intent, stored = receipts.lookup(
        tokens, actor, "change_patient_fact", frappe.request.headers.get("Idempotency-Key"), payload
    )
    if stored:
        return _replay(actor, practice, stored, "change_patient_fact", request_id)
    if not hmac.compare_digest(expected, patient["revision"]):
        raise ApiFault(409, "stale_revision")

    result = _apply_fact_change(patient, actor, command, request_id, tokens,
                                relationship_id=relationship_id, recipient=recipient)
    receipts.record(saved_name, intent, patient_id)
    return result


def _apply_fact_change(patient, actor, command, request_id, tokens, *,
                       relationship_id=None, recipient=None, review_id=None):
    practice, patient_id = patient["practice_id"], patient["patient_id"]
    kind = command["fact_kind"]
    if kind == "guarantor_assignment":
        command.pop("fact_kind")
        change = guarantors.change(patient, actor, _practice_day(practice), tokens=tokens,
                                   reviewed=review_id is not None, **command)
    elif kind == "coverage":
        command.pop("fact_kind")
        change = coverage.change(
            patient, actor=actor, tokens=tokens, reviewed_self=review_id is not None, **command,
        )
    else:
        from ..ehr_staff import publishing
        with publishing(patient, actor, privacy_party=recipient if kind == privacy.KIND else None):
            if kind == privacy.KIND:
                command.pop("fact_kind")
                change = privacy.change({**patient, "party_id": recipient}, **command)
            else:
                change = contacts.change(patient, **command)
    revision = uuid4().hex
    frappe.db.set_value("Registry Patient Role", patient_id, "revision_token", revision)
    rows = [*change["before"], *change["after"]]
    subjects = [patient_id, *(row["version_id"] for row in rows)]
    if review_id is not None:
        subjects.append(review_id)
    after = {"fact_kind": kind, "facts": change["after"]}
    if kind == privacy.KIND:
        subjects.append(recipient)
        if relationship_id is not None:
            related_roles = patients.roles_for_parties(practice, {recipient})
            for role_id in related_roles:
                frappe.db.set_value("Registry Patient Role", role_id, "revision_token", uuid4().hex)
            subjects.extend([relationship_id, *related_roles])
            after["relationship_id"] = relationship_id
    if kind == "guarantor_assignment":
        subjects.extend(row["party_id"] for row in rows)
        if existing := (command["values"] or {}).get("existing_guarantor"):
            subjects.append(existing["evidence_ref"])
            after["guarantor_verification"] = existing["evidence_ref"]
    if kind == "coverage":
        subjects.extend(row["values"]["subscriber_party_id"] for row in rows
                        if row["values"]["subscriber"] != "self")
        subscriber = (command["values"] or {}).get("subscriber")
        if isinstance(subscriber, dict) and "evidence_ref" in subscriber:
            subjects.append(subscriber["evidence_ref"])
            after["subscriber_verification"] = subscriber["evidence_ref"]
    _record(
        actor, "change_patient_fact", request_id, list(dict.fromkeys(subjects)),
        before={"fact_kind": kind, "facts": change["before"]}, after=after,
        value_owner=recipient if kind == privacy.KIND else patient_id,
    )
    return {"patient_id": patient_id, "revision": revision, "fact": change["result"]}


def _open_review(payload, practice, request_id):
    if payload.get("kind") == hard_delete.KIND:
        closed_fields(payload, {"practice_id", "kind", "proposed_action"})
        command = hard_delete.parse_proposal(payload["proposed_action"])
        patient = patients.get_patient(practice, command["patient_id"])
        actor = _hard_delete_actor(practice, patient["office_id"])
        return hard_delete.open_review(
            patient, actor, command, tokens=_handle_key(), request_id=request_id,
            key=frappe.request.headers.get("Idempotency-Key"),
        )
    if payload.get("kind") == lifecycle_reviews.KIND:
        closed_fields(payload, {"practice_id", "kind", "proposed_action"})
        command = lifecycle_reviews.read_command(payload["proposed_action"])
        patient = patients.get_patient(practice, command["patient_id"])
        actor = _lifecycle_actor(practice, patient["office_id"])
        return lifecycle_reviews.open_review(
            patient, actor, command, tokens=_handle_key(), request_id=request_id,
            key=frappe.request.headers.get("Idempotency-Key"),
        )
    if payload.get("kind") == duplicate_retirement.KIND:
        return duplicate_retirement.open_review(
            payload, practice, request_id, tokens=_handle_key(), key=frappe.request.headers.get("Idempotency-Key"),
        )
    if payload.get("kind") in identity_reviews.KINDS:
        return identity_reviews.open_review(
            payload, practice, request_id, tokens=_handle_key(), key=frappe.request.headers.get("Idempotency-Key"),
            day=_practice_day(practice),
        )
    proposed, command = reviews.parse_proposal(payload)
    purpose = _own_review_purpose(payload)
    actors = _actors(practice, reviews.capability(purpose))
    patient = patients.get_patient(practice, opaque_id(proposed["patient_id"]))
    actor = _actor_for(actors, patient["office_id"])
    return reviews.open_review(
        patient, actor, proposed, command, tokens=_handle_key(), request_id=request_id,
        key=frappe.request.headers.get("Idempotency-Key"),
        today=_practice_day(practice) if purpose else None,
    )


def _read_review(payload, practice, request_id):
    if payload.get("kind") == hard_delete.KIND:
        closed_fields(payload, {"practice_id", "kind", "review_id"})
        review, actor, patient = _scoped_hard_delete_review(practice, payload["review_id"])
        return {
            **hard_delete.read_review(review, actor, patient, tokens=_handle_key(), request_id=request_id),
            "patient_legal_name": patient["legal_name"], "patient_birth_date": patient["birth_date"],
        }
    if payload.get("kind") == lifecycle_reviews.KIND:
        closed_fields(payload, {"practice_id", "kind", "review_id"})
        review, actor, patient = _scoped_lifecycle_review(practice, payload["review_id"])
        return {
            **lifecycle_reviews.read_review(review, actor, patient, tokens=_handle_key(), request_id=request_id),
            "patient_legal_name": patient["legal_name"], "patient_birth_date": patient["birth_date"],
        }
    if payload.get("kind") == duplicate_retirement.KIND:
        return duplicate_retirement.read_review(payload, practice, request_id, tokens=_handle_key())
    if payload.get("kind") == split_reviews.KIND:
        return split_reviews.read_review(payload, practice, request_id, tokens=_handle_key())
    if payload.get("kind") in identity_reviews.KINDS:
        return identity_reviews.read_review(payload, practice, request_id, tokens=_handle_key())
    purpose = _own_review_purpose(payload)
    closed_fields(payload, {"practice_id", "review_id", *({"kind"} if purpose else set())})
    actors = _actors(practice, reviews.capability(purpose))
    review, actor = reviews.review_actor(practice, payload["review_id"], purpose=purpose,
                                        authorize=lambda office: _actor_for(actors, office))
    return reviews.read_review(review, actor, tokens=_handle_key(), request_id=request_id,
                               today=_practice_day(practice) if purpose else None)


def _decide_review(payload, practice, request_id):
    if payload.get("kind") == duplicate_retirement.KIND:
        return duplicate_retirement.decline(payload, practice, request_id, tokens=_handle_key())
    if payload.get("kind") == lifecycle_reviews.KIND:
        closed_fields(payload, {"practice_id", "kind", "review_id", "review_revision", "decision"})
        review, actor, patient = _scoped_lifecycle_review(practice, payload["review_id"])
        return lifecycle_reviews.decide(
            review, actor, patient, revision=payload["review_revision"], decision=payload["decision"],
            tokens=_handle_key(), request_id=request_id,
        )
    if payload.get("kind") == split_reviews.KIND:
        return split_reviews.decide_review(payload, practice, request_id, tokens=_handle_key())
    if payload.get("kind") in identity_reviews.KINDS:
        return identity_reviews.decide_review(payload, practice, request_id, tokens=_handle_key())
    purpose = _own_review_purpose(payload)
    closed_fields(payload, {"practice_id", "review_id", "review_revision", "decision", *({"kind"} if purpose else set())})
    actors = _actors(practice, reviews.capability(purpose))
    review, actor = reviews.review_actor(practice, payload["review_id"], purpose=purpose,
                                        authorize=lambda office: _actor_for(actors, office))
    tokens = _handle_key()

    def apply_change(patient, decider, command, *, review_id):
        return _apply_fact_change(patient, decider, command, request_id, tokens, review_id=review_id)

    return reviews.decide_review(
        review, actor, revision=payload["review_revision"], decision=payload["decision"], tokens=tokens,
        request_id=request_id, apply_change=apply_change, today=_practice_day(practice) if purpose else None,
    )


def _list_patient_lifecycle_reviews(payload, practice, request_id):
    closed_fields(payload, {"practice_id", "office_id"}, {"after"})
    office = opaque_id(payload["office_id"])
    _actor_for(_actors(practice, "patient.read"), office)
    actors = staff_workspace.patient_review_actors(practice, office, for_update=True)
    if not actors:
        raise ApiFault(403, "permission_denied")
    tokens = _handle_key()

    def project(review):
        try:
            patient = reviews._subject(review)
        except patients.PatientNotFound as error:
            raise ApiFault(404, "not_found") from error
        except ApiFault as fault:
            if fault.code != "stale_revision":
                raise
            raise ApiFault(404, "not_found") from fault
        actor = actors[review.purpose]
        if review.purpose == hard_delete.KIND:
            route = hard_delete.visible_route(review, actor, patient)
        else:
            command = reviews._proposal(review, tokens)
            route = lifecycle_reviews.visible_route(review, actor, patient, command)
        return {**reviews.review_summary(review, route), "kind": review.purpose}

    actor = next(iter(actors.values()))
    items, cursor = identity_reviews._visible_page(
        payload, actor, tokens, "patient-lifecycle-review-cursor", reviews.REVIEW,
        {"practice": practice, "office": office, "purpose": ["in", list(actors)], "state": "pending"},
        project, anchor=office,
    )
    _record(actor, "list_patient_lifecycle_reviews", request_id, [item["review_id"] for item in items])
    return {"items": items, "next_cursor": cursor}


def _list_coverage_reviews(payload, practice, request_id):
    closed_fields(payload, {"practice_id", "office_id"}, {"after"})
    actor = authorize_request(
        practice_id=practice, capability=reviews.CAPABILITY, office_id=opaque_id(payload["office_id"]), for_update=True,
    )
    after = opaque_id(payload["after"]) if "after" in payload else None
    return reviews.list_coverage_reviews(actor, after=after, request_id=request_id)


def _list_guarantor_reviews(payload, practice, request_id):
    closed_fields(payload, {"practice_id", "office_id"}, {"after"})
    office = opaque_id(payload["office_id"])
    actor = authorize_request(practice_id=practice, office_id=office, capability=guarantors.CAPABILITY, for_update=True)
    tokens = _handle_key()
    today = _practice_day(practice)
    items, cursor = identity_reviews._visible_page(
        payload, actor, tokens, "guarantor-review-cursor", reviews.REVIEW,
        {"practice": practice, "office": office, "purpose": reviews.GUARANTOR_PURPOSE, "state": "pending"},
        lambda review: reviews.guarantor_queue_item(review, actor, tokens, today), anchor=office,
    )
    _record(actor, "list_guarantor_reviews", request_id, [item["review_id"] for item in items])
    return {"items": items, "next_cursor": cursor}


def _own_review_purpose(payload):
    kind = payload.get("kind")
    if kind == reviews.GUARANTOR_PURPOSE or (kind == "own_record" and payload.get("reason_code") == reviews.GUARANTOR_REASON):
        return reviews.GUARANTOR_PURPOSE
    return None


def _review_capability(payload):
    kind = payload.get("kind")
    if kind == hard_delete.KIND:
        return hard_delete.CAPABILITY
    if kind == lifecycle_reviews.KIND:
        return lifecycle.CAPABILITY
    if kind == split_reviews.KIND:
        return split_reviews.CAPABILITY
    if kind == duplicate_retirement.KIND:
        return duplicate_retirement.CAPABILITY
    return identity_reviews.CAPABILITY if kind in identity_reviews.KINDS else reviews.capability(_own_review_purpose(payload))


def _list_own_record_notices(payload, practice, request_id):
    closed_fields(payload, {"practice_id"}, {"after", "office_id"})
    actor = authorize_request(
        practice_id=practice, capability=reviews.ACCOUNTANT_CAPABILITY,
        office_id=opaque_id(payload["office_id"]) if "office_id" in payload else None, for_update=True,
    )
    after = opaque_id(payload["after"]) if "after" in payload else None
    return reviews.list_notices(actor, after=after, request_id=request_id)


def _acknowledge_own_record_notice(payload, practice, request_id):
    closed_fields(payload, {"practice_id", "notice_id"}, {"office_id"})
    actor = authorize_request(
        practice_id=practice, capability=reviews.ACCOUNTANT_CAPABILITY,
        office_id=opaque_id(payload["office_id"]) if "office_id" in payload else None, for_update=True,
    )
    return reviews.acknowledge(actor, payload["notice_id"], request_id=request_id)


def _read_guarantor_communication(payload, practice, request_id):
    closed_fields(payload, {"practice_id", "patient_id", "relationship_id"})
    actors = _actors(practice, privacy.UPDATE_CAPABILITY)
    patient = patients.get_patient(practice, opaque_id(payload["patient_id"]))
    actor = _actor_for(actors, patient["office_id"])
    if not patient["active"]:
        raise ApiFault(404, "not_found")
    assignment = _current_guarantor(patient, opaque_id(payload["relationship_id"]))
    party = assignment["party_id"]
    instructions, _ = privacy.project(practice, party, _practice_day(practice))
    related_roles = patients.roles_for_parties(practice, {party})
    _record(
        actor, "read_patient", request_id,
        [patient["patient_id"], party, assignment["version_id"], *related_roles,
         *(row["version_id"] for row in instructions)], reason_code="guarantor_communication",
    )
    return {"communication_instructions": instructions}


def _review_contact_hold(payload, practice, request_id):
    closed_fields(payload, {"practice_id", "patient_id", "work_id", "channel"})
    actors = _actors(practice, privacy.RESOLVE_CAPABILITY)
    patient = patients.get_patient(practice, opaque_id(payload["patient_id"]))
    actor = _actor_for(actors, patient["office_id"])
    return privacy.review_hold(
        patient, actor, work_id=opaque_id(payload["work_id"]), channel=payload["channel"],
        day=_practice_day(practice), request_id=request_id, tokens=_handle_key(),
    )


def _resolve_contact_delivery(payload, practice, request_id):
    closed_fields(payload, {"practice_id", "patient_id", "role", "channel", "contact_ref"})
    actors = _actors(practice, privacy.RESOLVE_CAPABILITY)
    patient = patients.get_patient(practice, opaque_id(payload["patient_id"]))
    actor = _actor_for(actors, patient["office_id"])
    return privacy.resolve(
        patient, actor, role=payload["role"], channel=payload["channel"], contact_ref=payload["contact_ref"],
        day=_practice_day(practice), request_id=request_id, tokens=_handle_key(),
    )


def _list_contact_holds(payload, practice, request_id):
    closed_fields(payload, {"practice_id", "patient_id"}, {"after"})
    actors = _actors(practice, privacy.RESOLVE_CAPABILITY)
    patient = patients.get_patient(practice, opaque_id(payload["patient_id"]))
    actor = _actor_for(actors, patient["office_id"])
    after = opaque_id(payload["after"]) if "after" in payload else None
    result = privacy.list_holds(patient, actor, after=after)
    _record(actor, "read_patient", request_id, [patient["patient_id"], *(row["work_id"] for row in result["items"])],
            reason_code="list_contact_holds")
    return result


def _change_owner_link(payload, practice, request_id):
    actor = owner_links.manager(practice, for_update=True)
    action = payload.get("action")
    if action not in ("record", "change", "end"):
        raise ApiFault(400, "invalid_request")
    apply = {"record": owner_links.record, "change": owner_links.change, "end": owner_links.end}[action]
    return apply(
        actor, payload, key=frappe.request.headers.get("Idempotency-Key"),
        tokens=_handle_key(), request_id=request_id,
    )


def _open_owner_link_review(payload, practice, request_id):
    actor = owner_links.manager(practice, for_update=True)
    return owner_reviews.open_review(
        actor, payload, key=frappe.request.headers.get("Idempotency-Key"),
        tokens=_handle_key(), request_id=request_id,
    )


def _read_owner_link_review(payload, practice, request_id):
    closed_fields(payload, {"practice_id", "review_id"})
    actor = owner_reviews.reviewer(practice, for_update=True)
    return owner_reviews.read_review(actor, payload["review_id"], tokens=_handle_key(), request_id=request_id)


def _decide_owner_link_review(payload, practice, request_id):
    closed_fields(payload, {"practice_id", "review_id", "review_revision", "decision"})
    actor = owner_reviews.reviewer(practice, for_update=True)
    return owner_reviews.decide_review(
        actor, payload["review_id"], revision=payload["review_revision"], decision=payload["decision"],
        tokens=_handle_key(), request_id=request_id,
    )


def _list_owner_link_reviews(payload, practice, request_id):
    closed_fields(payload, {"practice_id"}, {"after"})
    actor = owner_reviews.reviewer(practice, for_update=True)
    return owner_reviews.list_reviews(actor, after=payload.get("after"), tokens=_handle_key(), request_id=request_id)


def _list_owner_escalations(payload, practice, request_id):
    closed_fields(payload, {"practice_id"}, {"after"})
    actor = owner_escalations.reader(practice, for_update=True)
    return owner_escalations.list_work(actor, after=payload.get("after"), tokens=_handle_key(), request_id=request_id)


def _list_owner_notice_work(payload, practice, request_id):
    closed_fields(payload, {"practice_id"}, {"after"})
    actor = owner_reviews.notice_work_reader(practice, for_update=True)
    return owner_notices.list_work(actor, after=payload.get("after"), request_id=request_id)


def _list_owner_links(payload, practice, request_id):
    closed_fields(payload, {"practice_id"}, {"after"})
    actor = owner_links.manager(practice, for_update=True)
    return owner_links.list_links(actor, after=payload.get("after"), request_id=request_id)


def _list_owner_link_changes(payload, practice, request_id):
    closed_fields(payload, {"practice_id", "owner_link_id"}, {"after_sequence"})
    actor = owner_links.manager(practice, for_update=True)
    return owner_links.list_changes(
        actor, payload["owner_link_id"], after_sequence=payload.get("after_sequence", 0), request_id=request_id,
    )


def _list_owner_link_notices(payload, practice, request_id):
    closed_fields(payload, {"practice_id"}, {"after"})
    actor = owner_links.notice_reader(practice, for_update=True)
    return owner_links.list_notices(actor, after=payload.get("after"), request_id=request_id)


def _response(handler, capability, *, office_required=False, preflight=None, prefetch=None, link_action=False,
              postcommit=None):
    request_id = uuid4().hex
    frappe.flags.disable_traceback = True
    conflict_fact_id = None
    unexpected_type = None
    try:
        require_staff_session()
        request = frappe.request
        if request.args:
            raise ApiFault(400, "invalid_request")
        payload = request_payload(request.get_json(silent=True), request.mimetype)
        practice = opaque_id(payload.get("practice_id"))
        if callable(capability):
            capability = capability(payload)
        if link_action:
            # Link actions preflight both patient.read and patient.ehr.link.
            # The link service owns its connections and audit commits. Never
            # hold the outer practice lock across an EHR read or write.
            from .. import ehr_link_site
            result = ehr_link_site.execute(handler, payload, practice)
            return {"status": "ok", "request_id": request_id, "result": result}
        # Preflight prevents requests without a relevant grant from taking a
        # practice lock. The handler rechecks current grants under the lock.
        if preflight is not None:
            preflight(practice)
        elif office_required:
            authorize_request(
                practice_id=practice, capability=capability,
                office_id=opaque_id(payload.get("office_id")),
            )
        else:
            _actors(practice, capability, for_update=False)
        # An optional provider read must follow authorization and precede the practice lock.
        options = {"prepared": prefetch(payload, practice)} if prefetch else {}
        if frappe.db.get_value(
            "Registry Practice", {"name": practice, "active": 1}, "name", for_update=True
        ) != practice:
            raise ApiFault(403, "permission_denied")
        result = handler(payload, practice, request_id, **options)
        audit.commit_and_anchor(practice)
        if postcommit:
            postcommit(payload, practice, result)
        if isinstance(result, charge_reconciliation.BillingHold):
            frappe.local.response["http_status_code"] = 409
            return {"status": "error", "request_id": request_id, "code": "action_held"}
        if isinstance(result, same_person.RegistrationHold):
            frappe.local.response["http_status_code"] = 409
            return {"status": "error", "request_id": request_id, "code": "linked_patient_role",
                    "work_id": result.work_id}
        if isinstance(result, duplicate_retirement.RetirementHold):
            frappe.local.response["http_status_code"] = 409
            return {"status": "error", "request_id": request_id, "code": result.code, "work_id": result.work_id}
        if isinstance(result, hard_delete.EligibilityHold):
            frappe.local.response["http_status_code"] = 409
            return {"status": "error", "request_id": request_id, "code": result.code}
        return {"status": "ok", "request_id": request_id, "result": result}
    except ApiFault as fault:
        status, code = fault.status, fault.code
        if code == "coverage_overlap":
            conflict_fact_id = fault.conflict_fact_id
    except frappe.PermissionError:
        status, code = 403, "permission_denied"
    except patients.PatientNotFound:
        status, code = 404, "not_found"
    except patients.PatientInputError:
        status, code = 400, "invalid_request"
    except patients.PatientRevisionConflict:
        status, code = 409, "stale_revision"
    except audit.AuditOutcomeIndeterminate:
        status, code = 503, "outcome_indeterminate"
    except audit.AuditUnavailable:
        status, code = 503, "temporarily_unavailable"
    except Exception as error:
        unexpected_type = type(error).__name__
        status, code = 503, "temporarily_unavailable"
    frappe.db.rollback()
    if unexpected_type:
        # Log outside the exception context so a handler cannot attach the patient traceback.
        # A failed diagnostic write must still allow the generic response.
        with suppress(Exception):
            frappe.logger("registry").error(
                "Registry request failed (%s, %s, %s)", handler.__name__, request_id, unexpected_type
            )
    frappe.local.response["http_status_code"] = status
    response = {"status": "error", "request_id": request_id, "code": code}
    if conflict_fact_id is not None:
        response["conflict_fact_id"] = conflict_fact_id
    return response


@frappe.whitelist(methods=["POST"])
def search_candidates(request=None):
    return _response(_search, "patient.search")


@frappe.whitelist(methods=["POST"])
def register_patient(request=None):
    return _response(_register, "patient.register", office_required=True)


@frappe.whitelist(methods=["POST"])
def verify_guarantor_match(request=None):
    return _response(_verify_guarantor, guarantor_registration.VERIFY_CAPABILITY, office_required=True)


@frappe.whitelist(methods=["POST"])
def read_patient(request=None):
    return _response(_read, "patient.read")


@frappe.whitelist(methods=["POST"])
def read_role_party(request=None):
    return _response(_read_role_party, guarantors.READ_CAPABILITY)


def _link_response(action):
    from ..ehr_link import LINK_CAPABILITY

    return _response(action, LINK_CAPABILITY, office_required=True, link_action=True)


@frappe.whitelist(methods=["POST"])
def preview_ehr_link(request=None):
    from .. import ehr_staff
    return _link_response(ehr_staff.preview)


@frappe.whitelist(methods=["POST"])
def confirm_ehr_link(request=None):
    from .. import ehr_staff
    return _link_response(ehr_staff.confirm)


@frappe.whitelist(methods=["POST"])
def reconcile_ehr_link(request=None):
    from .. import ehr_staff
    return _link_response(ehr_staff.reconcile)


@frappe.whitelist(methods=["POST"])
def compare_pending_ehr_link(request=None):
    from .. import ehr_staff
    return _link_response(ehr_staff.compare_pending)


@frappe.whitelist(methods=["POST"])
def compare_recovered_ehr_link(request=None):
    from .. import ehr_staff
    return _link_response(ehr_staff.compare_recovered)


@frappe.whitelist(methods=["POST"])
def confirm_recovered_ehr_link(request=None):
    from .. import ehr_staff
    return _link_response(ehr_staff.confirm_recovered)


@frappe.whitelist(methods=["POST"])
def decide_ehr_correction(request=None):
    from ..ehr_review import REVIEW_CAPABILITY
    return _response(_decide_ehr_work, REVIEW_CAPABILITY)


@frappe.whitelist(methods=["POST"])
def reassert_ehr_birth_date(request=None):
    from ..ehr_review import REVIEW_CAPABILITY
    return _response(_reassert_birth_date, REVIEW_CAPABILITY)


@frappe.whitelist(methods=["POST"])
def update_patient(request=None):
    return _response(_update, "patient.update")


@frappe.whitelist(methods=["POST"])
def verify_coverage_subscriber(request=None):
    return _response(_verify_coverage_subscriber, guarantor_registration.VERIFY_CAPABILITY)


@frappe.whitelist(methods=["POST"])
def verify_guarantor_assignment(request=None):
    return _response(_verify_guarantor_assignment, guarantor_registration.VERIFY_CAPABILITY)


@frappe.whitelist(methods=["POST"])
def change_patient_fact(request=None):
    return _response(_change_fact, fact_capability)


@frappe.whitelist(methods=["POST"])
def change_owner_link(request=None):
    return _response(_change_owner_link, owner_links.CAPABILITY, preflight=owner_links.manager)


@frappe.whitelist(methods=["POST"])
def list_owner_links(request=None):
    return _response(_list_owner_links, owner_links.CAPABILITY, preflight=owner_links.manager)


@frappe.whitelist(methods=["POST"])
def list_owner_link_changes(request=None):
    return _response(_list_owner_link_changes, None, preflight=owner_links.manager)


@frappe.whitelist(methods=["POST"])
def list_owner_link_notices(request=None):
    return _response(_list_owner_link_notices, None, preflight=owner_links.notice_reader)


@frappe.whitelist(methods=["POST"])
def open_owner_link_review(request=None):
    return _response(_open_owner_link_review, None, preflight=owner_links.manager)


@frappe.whitelist(methods=["POST"])
def list_owner_link_reviews(request=None):
    return _response(_list_owner_link_reviews, None, preflight=owner_reviews.reviewer)


@frappe.whitelist(methods=["POST"])
def read_owner_link_review(request=None):
    return _response(_read_owner_link_review, None, preflight=owner_reviews.reviewer)


@frappe.whitelist(methods=["POST"])
def decide_owner_link_review(request=None):
    return _response(_decide_owner_link_review, None, preflight=owner_reviews.reviewer)


@frappe.whitelist(methods=["POST"])
def list_owner_escalations(request=None):
    return _response(_list_owner_escalations, None, preflight=owner_escalations.reader)


@frappe.whitelist(methods=["POST"])
def list_owner_notice_work(request=None):
    return _response(_list_owner_notice_work, None, preflight=owner_reviews.notice_work_reader)


@frappe.whitelist(methods=["POST"])
def open_review(request=None):
    return _response(_open_review, _review_capability)


@frappe.whitelist(methods=["POST"])
def read_review(request=None):
    return _response(_read_review, _review_capability)


@frappe.whitelist(methods=["POST"])
def decide_review(request=None):
    return _response(_decide_review, _review_capability)


@frappe.whitelist(methods=["POST"])
def list_split_reviews(request=None):
    return _response(split_reviews.list_reviews, None, preflight=split_reviews.reader)


def _list_identity_reviews(payload, practice, request_id):
    return identity_reviews.list_reviews(payload, practice, request_id, tokens=_handle_key())


def _list_active_identity_links(payload, practice, request_id):
    return identity_reviews.list_active_links(payload, practice, request_id, tokens=_handle_key())


@frappe.whitelist(methods=["POST"])
def list_identity_reviews(request=None):
    return _response(_list_identity_reviews, identity_reviews.CAPABILITY)


@frappe.whitelist(methods=["POST"])
def list_active_identity_links(request=None):
    return _response(_list_active_identity_links, identity_reviews.CAPABILITY)


def _retire_duplicate(payload, practice, request_id):
    opaque_id(frappe.request.headers.get("Idempotency-Key"))
    return duplicate_retirement.retire(payload, practice, request_id, tokens=_handle_key())


def _lifecycle_actor(practice, office):
    actor = _actor_for(_actors(practice, lifecycle.CAPABILITY), office)
    _actor_for(_actors(practice, "patient.read"), office)
    return actor


def _hard_delete_actor(practice, office):
    actor = _actor_for(_actors(practice, hard_delete.CAPABILITY), office)
    _actor_for(_actors(practice, "patient.read"), office)
    return actor


def _scoped_hard_delete_review(practice, review_id):
    review = reviews._get(practice, review_id, purpose=hard_delete.KIND)
    actor = _hard_delete_actor(practice, review.office)
    return review, actor, reviews._subject(review)


def _remove_patient(payload, practice, request_id):
    tokens = _handle_key()
    actor = next(iter(_actors(practice, hard_delete.CAPABILITY).values()))
    name, intent, stored = receipts.lookup(
        tokens, actor, "hard_delete_patient", frappe.request.headers.get("Idempotency-Key"), payload,
    )
    if stored:
        result_ref = frappe.db.get_value(receipts.TYPE, name, "result_ref", for_update=True)
        office, result = audit.removal_receipt(practice, stored, result_ref, roster_id=actor.roster_id)
        actor = _hard_delete_actor(practice, office)
        _record(actor, "replay_hard_delete_patient", request_id, [stored, result_ref])
        return result
    review, actor, patient = _scoped_hard_delete_review(practice, payload.get("review_id"))
    return hard_delete.remove(review, actor, patient, payload, tokens=tokens, request_id=request_id,
                              receipt_name=name, receipt_intent=intent)


@frappe.whitelist(methods=["POST"])
def hard_delete_patient(request=None):
    return _response(_remove_patient, hard_delete.CAPABILITY)


def _scoped_lifecycle_review(practice, review_id):
    return lifecycle_reviews.scoped_review(practice, review_id, lambda office: _lifecycle_actor(practice, office))


def _change_lifecycle(payload, practice, request_id, operation):
    action = {key: value for key, value in payload.items() if key not in {"practice_id", "review_id", "review_revision"}}
    command = lifecycle.parse_command(action, operation)
    if {"review_id", "review_revision"} & payload.keys():
        if not {"review_id", "review_revision"} <= payload.keys():
            raise ApiFault(400, "invalid_request")
        review, actor, patient = _scoped_lifecycle_review(practice, payload["review_id"])
        return lifecycle_reviews.decide(
            review, actor, patient, revision=payload["review_revision"], decision="approve",
            submitted_command=command, tokens=_handle_key(), request_id=request_id,
        )
    patient = patients.get_patient(practice, command["patient_id"])
    actor = _lifecycle_actor(practice, patient["office_id"])
    return lifecycle.execute(patient, actor, command, tokens=_handle_key(), request_id=request_id,
                             key=frappe.request.headers.get("Idempotency-Key"))


def _deactivate_patient(payload, practice, request_id):
    return _change_lifecycle(payload, practice, request_id, lifecycle.DEACTIVATE)


def _reactivate_patient(payload, practice, request_id):
    return _change_lifecycle(payload, practice, request_id, lifecycle.REACTIVATE)


@frappe.whitelist(methods=["POST"])
def deactivate_patient(request=None):
    return _response(_deactivate_patient, lifecycle.CAPABILITY)


@frappe.whitelist(methods=["POST"])
def reactivate_patient(request=None):
    return _response(_reactivate_patient, lifecycle.CAPABILITY)


def _list_death_reviews(payload, practice, request_id):
    closed_fields(payload, {"practice_id", "office_id"}, {"after"})
    office = opaque_id(payload["office_id"])
    actor = _lifecycle_actor(practice, office)
    return lifecycle.list_role_work(actor, office, after=payload.get("after"), request_id=request_id)


@frappe.whitelist(methods=["POST"])
def list_death_reviews(request=None):
    return _response(_list_death_reviews, lifecycle.CAPABILITY, office_required=True)


def _list_duplicate_work(payload, practice, request_id):
    return duplicate_retirement.list_work(payload, practice, request_id, tokens=_handle_key())


def _read_gateway_handoff(payload, practice, request_id):
    return gateway_handoff.read(payload, practice, request_id, tokens=_handle_key())


def _decide_gateway_handoff(payload, practice, request_id):
    return gateway_handoff.decide(payload, practice, request_id, tokens=_handle_key())


def _list_charge_reconciliation(payload, practice, request_id):
    actor, access = duplicate_retirement.work_reader(practice, for_update=True)
    if access == "manager":
        charge_reconciliation.escalate_due(actor, _practice_day(practice), request_id=request_id)
    return charge_reconciliation.list_work(actor, access, payload, tokens=_handle_key(), request_id=request_id)


def _list_duplicate_reviews(payload, practice, request_id):
    return duplicate_retirement.list_reviews(payload, practice, request_id, tokens=_handle_key())


@frappe.whitelist(methods=["POST"])
def retire_duplicate(request=None):
    return _response(_retire_duplicate, duplicate_retirement.CAPABILITY)


@frappe.whitelist(methods=["POST"])
def list_duplicate_reviews(request=None):
    return _response(_list_duplicate_reviews, duplicate_retirement.CAPABILITY)


@frappe.whitelist(methods=["POST"])
def list_duplicate_work(request=None):
    return _response(_list_duplicate_work, None, preflight=duplicate_retirement.work_reader)


@frappe.whitelist(methods=["POST"])
def read_gateway_handoff(request=None):
    return _response(_read_gateway_handoff, None, preflight=gateway_handoff.review_actor)


@frappe.whitelist(methods=["POST"])
def decide_gateway_handoff(request=None):
    return _response(_decide_gateway_handoff, None, preflight=gateway_handoff.review_actor)


@frappe.whitelist(methods=["POST"])
def list_charge_reconciliation(request=None):
    return _response(_list_charge_reconciliation, None, preflight=duplicate_retirement.work_reader)


@frappe.whitelist(methods=["POST"])
def list_patient_lifecycle_reviews(request=None):
    return _response(_list_patient_lifecycle_reviews, "patient.read", office_required=True)


@frappe.whitelist(methods=["POST"])
def list_coverage_reviews(request=None):
    return _response(_list_coverage_reviews, reviews.CAPABILITY, office_required=True)


@frappe.whitelist(methods=["POST"])
def list_guarantor_reviews(request=None):
    return _response(_list_guarantor_reviews, guarantors.CAPABILITY, office_required=True)


@frappe.whitelist(methods=["POST"])
def list_review_notices(request=None):
    return _response(_list_own_record_notices, reviews.ACCOUNTANT_CAPABILITY)


@frappe.whitelist(methods=["POST"])
def acknowledge_review_notice(request=None):
    return _response(_acknowledge_own_record_notice, reviews.ACCOUNTANT_CAPABILITY)


@frappe.whitelist(methods=["POST"])
def read_guarantor_communication(request=None):
    return _response(_read_guarantor_communication, privacy.UPDATE_CAPABILITY)


@frappe.whitelist(methods=["POST"])
def review_contact_hold(request=None):
    return _response(_review_contact_hold, privacy.RESOLVE_CAPABILITY)


@frappe.whitelist(methods=["POST"])
def resolve_contact_delivery(request=None):
    return _response(_resolve_contact_delivery, privacy.RESOLVE_CAPABILITY)


@frappe.whitelist(methods=["POST"])
def list_contact_holds(request=None):
    return _response(_list_contact_holds, privacy.RESOLVE_CAPABILITY)


@frappe.whitelist(methods=["POST"])
def list_alf_locations(request=None):
    return _response(sessions.list_alf_locations, sessions.CAPABILITY, office_required=True)


@frappe.whitelist(methods=["POST"])
def register_alf_location(request=None):
    return _response(sessions.register_alf_location, sessions.CAPABILITY, office_required=True)


@frappe.whitelist(methods=["POST"])
def set_alf_agreement(request=None):
    return _response(sessions.set_alf_agreement, sessions.CAPABILITY, office_required=True)


@frappe.whitelist(methods=["POST"])
def session_demand(request=None):
    return _response(sessions.session_demand, sessions.CAPABILITY, office_required=True,
                     prefetch=sessions.prepare_coverage)


@frappe.whitelist(methods=["POST"])
def list_sessions(request=None):
    return _response(sessions.list_sessions, sessions.CAPABILITY, office_required=True,
                     postcommit=sessions.apply_documentation_status)


@frappe.whitelist(methods=["POST"])
def book_session(request=None):
    return _response(sessions.book_session, sessions.CAPABILITY, office_required=True,
                     postcommit=sessions.apply_documentation_status)


@frappe.whitelist(methods=["POST"])
def advance_session(request=None):
    return _response(sessions.advance_session, sessions.CAPABILITY, office_required=True,
                     postcommit=sessions.apply_documentation_status)


@frappe.whitelist(methods=["POST"])
def prepare_mock_billing(request=None):
    return _response(sessions.prepare_mock_billing, sessions.CAPABILITY, office_required=True,
                     prefetch=sessions.prepare_documentation_status)


@frappe.whitelist(methods=["POST"])
def staff_contexts(request=None):
    request_id = uuid4().hex
    frappe.flags.disable_traceback = True
    try:
        user = require_staff_session()
        http = frappe.request
        if http.args:
            raise ApiFault(400, "invalid_request")
        payload = request_payload(http.get_json(silent=True), http.mimetype)
        closed_fields(payload, set())
        return {"status": "ok", "request_id": request_id, "result": {
            "contexts": staff_workspace.list_contexts(user),
        }}
    except ApiFault as fault:
        frappe.local.response["http_status_code"] = fault.status
        return {"status": "error", "request_id": request_id, "code": fault.code}
    except frappe.PermissionError:
        frappe.local.response["http_status_code"] = 403
        return {"status": "error", "request_id": request_id, "code": "permission_denied"}


def prevent_cache(request, response):
    if response is not None and (
        request.path.rstrip("/") in ("/registry-staff", "/api/method/open_practice.patient_portal.installed.api.page")
        or request.path.rsplit("/", 1)[-1].startswith("open_practice.registry.api.v1.")
        or request.path.rstrip("/").endswith(".compare_submitted_diagnoses")
        or getattr(frappe.flags, "submitted_diagnosis_read", False)
        or getattr(frappe.flags, "clinical_change_read", False)
        or getattr(frappe.flags, "claim_result_read", False)
    ):
        response.headers["Cache-Control"] = "no-store"
