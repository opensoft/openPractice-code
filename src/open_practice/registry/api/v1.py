"""Versioned staff registry API. Protected responses cross the audit boundary."""

import hashlib
import hmac
from uuid import uuid4

import frappe

from .. import audit, patients, receipts
from ..frappe_context import authorize_request, require_staff_session
from ..tokens import RegistryTokens, canonical_json
from ..transport import ApiFault, closed_fields, opaque_id, request_payload


PAGE_SIZE = 25
DISTINCT_REASONS = {"verified_distinct", "identity_unconfirmed"}
UPDATE_REASONS = {"verified_correction", "recorded_in_error", "patient_reported"}


def _actors(practice, capability, *, for_update=True):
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
    if not actors:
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
        return RegistryTokens(bytes.fromhex(frappe.conf.get("registry_audit_key") or ""))
    except (ValueError, TypeError):
        raise ApiFault(503, "temporarily_unavailable") from None


def _extend_digest(digest, rows):
    for row in rows:
        digest = hashlib.sha256(
            canonical_json([digest, row["patient_id"], row["party_id"], row["revision"]])
        ).hexdigest()
    return digest


def _record(actor, action, request_id, subjects, **changes):
    audit.record_event(
        actor, action=action, request_id=request_id, subjects=subjects, **changes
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
    else:
        closed_fields(payload, {"practice_id", "legal_name", "birth_date"})
        identity = patients.parse_identity(payload["legal_name"], payload["birth_date"])
        after, digest, count = None, "", 0
    offices = None if None in actors else list(actors)
    rows = patients.find_candidates(practice, offices, identity, after=after, limit=PAGE_SIZE + 1)
    page = rows[:PAGE_SIZE]
    subjects = {}
    result = []
    for row in page:
        actor = _actor_for(actors, row["office_id"])
        subjects.setdefault(actor, []).extend([row["patient_id"], row["party_id"]])
        result.append({field: row[field] for field in ("patient_id", "legal_name", "birth_date", "active")})
    if not subjects:
        subjects[next(iter(actors.values()))] = []
    for actor, keys in subjects.items():
        _record(actor, "search_candidates", request_id, keys)
    handle = {"identity": identity, "digest": _extend_digest(digest, page), "count": count + len(page)}
    if len(rows) > PAGE_SIZE:
        handle["after"] = page[-1]["patient_id"]
        return {"items": result, "next_cursor": tokens.seal("cursor", scope, handle)}
    return {"items": result, "match_check": tokens.seal("match", scope, handle)}


def _current_match_set(practice, identity):
    after, count, digest = None, 0, ""
    while True:
        page = patients.find_candidates(practice, None, identity, after=after, limit=PAGE_SIZE)
        count += len(page)
        digest = _extend_digest(digest, page)
        if len(page) < PAGE_SIZE:
            return digest, count
        after = page[-1]["patient_id"]


def _read(payload, practice, request_id):
    closed_fields(payload, {"practice_id", "patient_id"}, {"as_of", "include_history"})
    if "include_history" in payload and type(payload["include_history"]) is not bool:
        raise ApiFault(400, "invalid_request")
    actors = _actors(practice, "patient.read")
    patient = patients.get_patient(practice, opaque_id(payload["patient_id"]))
    actor = _actor_for(actors, patient["office_id"])
    if "as_of" in payload or payload.get("include_history"):
        raise ApiFault(409, "action_held")
    _record(actor, "read_patient", request_id, [patient["patient_id"]])
    return patient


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
    if payload["registration_mode"] == "reuse_party":
        raise ApiFault(409, "action_held")
    if payload["registration_mode"] != "new_party" or {"candidate_token", "evidence_ref"} & payload.keys():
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
    match = tokens.open(payload["match_check"], "match", _search_scope(practice, {None: reviewer}))
    if any(data[field] != match["identity"][field] for field in ("match_key", "birth_date")):
        raise ApiFault(409, "refresh_search")
    digest, count = _current_match_set(practice, data)
    if not hmac.compare_digest(match["digest"], digest) or match["count"] != count:
        raise ApiFault(409, "refresh_search")
    if count and reason is None:
        raise ApiFault(400, "invalid_request")
    if patients.has_unreviewed_party_match(practice, data):
        raise ApiFault(409, "action_held")
    patient = patients.create_patient(practice, office, data)
    _record(actor, "register_patient", request_id, [patient["patient_id"]], after=patient, reason_code=reason)
    receipts.record(receipt, intent, patient["patient_id"])
    return patient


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
    updated = patients.update_patient(current, changes, expected_revision=revision)
    _record(actor, "update_patient", request_id, [patient_id], before=current, after=updated, reason_code=reason)
    receipts.record(receipt, intent, patient_id)
    return updated


def _response(handler, capability, *, office_required=False):
    request_id = uuid4().hex
    frappe.flags.disable_traceback = True
    try:
        require_staff_session()
        request = frappe.request
        if request.args:
            raise ApiFault(400, "invalid_request")
        payload = request_payload(request.get_json(silent=True), request.mimetype)
        practice = opaque_id(payload.get("practice_id"))
        # Preflight prevents requests without a relevant grant from taking a
        # practice lock. The handler rechecks current grants under the lock.
        if office_required:
            authorize_request(
                practice_id=practice, capability=capability,
                office_id=opaque_id(payload.get("office_id")),
            )
        else:
            _actors(practice, capability, for_update=False)
        if frappe.db.get_value(
            "Registry Practice", {"name": practice, "active": 1}, "name", for_update=True
        ) != practice:
            raise ApiFault(403, "permission_denied")
        result = handler(payload, practice, request_id)
        audit.commit_and_anchor(practice)
        return {"status": "ok", "request_id": request_id, "result": result}
    except ApiFault as fault:
        status, code = fault.status, fault.code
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
        frappe.logger("registry").error(
            "Registry request failed (%s, %s, %s)", handler.__name__, request_id, type(error).__name__
        )
        status, code = 503, "temporarily_unavailable"
    frappe.db.rollback()
    frappe.local.response["http_status_code"] = status
    return {"status": "error", "request_id": request_id, "code": code}


@frappe.whitelist(methods=["POST"])
def search_candidates(request=None):
    return _response(_search, "patient.search")


@frappe.whitelist(methods=["POST"])
def register_patient(request=None):
    return _response(_register, "patient.register", office_required=True)


@frappe.whitelist(methods=["POST"])
def read_patient(request=None):
    return _response(_read, "patient.read")


@frappe.whitelist(methods=["POST"])
def update_patient(request=None):
    return _response(_update, "patient.update")


def prevent_cache(request, response):
    if response is not None and request.path.rsplit("/", 1)[-1].startswith(
        "open_practice.registry.api.v1."
    ):
        response.headers["Cache-Control"] = "no-store"
