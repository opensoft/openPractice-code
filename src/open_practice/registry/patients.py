"""Administrative patient inputs, exact matching, and registry persistence."""

from datetime import date
from hashlib import sha256
import json
import re
import unicodedata
from uuid import uuid4


class PatientInputError(ValueError):
    """A request contains incomplete or unsupported administrative input."""


class PatientNotFound(LookupError):
    """The patient role does not exist in the selected practice."""


class PatientRevisionConflict(Exception):
    """A patient change no longer has the expected revision."""


OPTIONAL_FIELDS = ("preferred_name", "preferred_language", "gender_identity", "pronouns")
IDENTITY_FIELDS = ("legal_name", "birth_date")
REQUIRED_FIELDS = {*IDENTITY_FIELDS, "administrative_sex"}
DEMOGRAPHICS = REQUIRED_FIELDS.union(OPTIONAL_FIELDS)
ADMINISTRATIVE_SEX = {"female", "male", "other", "unknown"}
MAX_PAGE_SIZE = 100
LANGUAGE_TAG = re.compile(
    r"(?:[a-z]{2,3}(?:-[a-z]{3}){0,3}|[a-z]{4}|[a-z]{5,8})"
    r"(?:-[a-z]{4})?(?:-(?:[a-z]{2}|[0-9]{3}))?"
    r"(?P<variants>(?:-(?:[a-z0-9]{5,8}|[0-9][a-z0-9]{3}))*)"
    r"(?P<extensions>(?:-[0-9a-wy-z](?:-[a-z0-9]{2,8})+)*)"
    r"(?:-x(?:-[a-z0-9]{1,8})+)?",
    re.IGNORECASE | re.ASCII,
)
PRIVATE_LANGUAGE_TAG = re.compile(r"x(?:-[a-z0-9]{1,8})+", re.IGNORECASE | re.ASCII)
GRANDFATHERED_LANGUAGE_TAGS = {
    "art-lojban", "cel-gaulish", "en-gb-oed", "i-ami", "i-bnn", "i-default",
    "i-enochian", "i-hak", "i-klingon", "i-lux", "i-mingo", "i-navajo", "i-pwn",
    "i-tao", "i-tay", "i-tsu", "no-bok", "no-nyn", "sgn-be-fr", "sgn-be-nl",
    "sgn-ch-de", "zh-guoyu", "zh-hakka", "zh-min", "zh-min-nan", "zh-xiang",
}
PATIENT_PARTY_JOIN = """
    FROM `tabRegistry Patient Role` AS patient
    JOIN `tabRegistry Party` AS party
      ON party.name = patient.party AND party.practice = patient.practice
"""
IDENTITY_PROJECTION = """
    patient.name AS patient_id, party.name AS party_id, patient.office AS office_id,
    patient.revision_token AS revision, patient.active, patient.deactivated_on, patient.deactivation_reason,
    patient.reactivated_on,
    party.legal_name_json, party.birth_date
"""


def _text(value):
    if (
        not isinstance(value, str)
        or not value.strip()
        or len(value) > 140
        or any(unicodedata.category(char) in {"Cc", "Cs"} for char in value)
    ):
        raise PatientInputError("Invalid administrative field.")
    return value.strip()


def _legal_name(value):
    if not isinstance(value, dict):
        raise PatientInputError("Invalid legal name.")
    if set(value) == {"single"}:
        return {"single": _text(value["single"])}
    if not {"family", "given"} <= value.keys() or value.keys() - {"family", "given", "suffix"}:
        raise PatientInputError("Invalid legal name.")
    given = value["given"]
    if isinstance(given, str):
        given = [given]
    if not isinstance(given, list) or not 1 <= len(given) <= 16:
        raise PatientInputError("Invalid legal name.")
    result = {"family": _text(value["family"]), "given": [_text(name) for name in given]}
    if "suffix" in value:
        result["suffix"] = _text(value["suffix"])
    return result


def _birth_date(value):
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
        raise PatientInputError("Invalid birth date.")
    try:
        return date.fromisoformat(value).isoformat()
    except ValueError:
        raise PatientInputError("Invalid birth date.") from None


def _match_part(value):
    return unicodedata.normalize("NFC", " ".join(value.casefold().split()))


def _json(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True)


def parse_party_name(legal_name):
    """Preserve display spelling and compare the permitted exact-match parts."""
    name = _legal_name(legal_name)
    if "single" in name:
        comparison = ["single", _match_part(name["single"])]
    else:
        comparison = ["structured", _match_part(name["family"]), _match_part(name["given"][0])]
    return {
        "legal_name": name,
        "match_key": sha256(_json(comparison).encode()).hexdigest(),
    }


def parse_identity(legal_name, birth_date):
    return {**parse_party_name(legal_name), "birth_date": _birth_date(birth_date)}


def _language(value):
    value = _text(value)
    lowercase = value.lower()
    if lowercase in GRANDFATHERED_LANGUAGE_TAGS or PRIVATE_LANGUAGE_TAG.fullmatch(value):
        return value
    match = LANGUAGE_TAG.fullmatch(lowercase)
    if match:
        variants = match["variants"].split("-")[1:]
        singletons = [item for item in match["extensions"].split("-") if len(item) == 1]
        if len(variants) == len(set(variants)) and len(singletons) == len(set(singletons)):
            return value
    raise PatientInputError("Invalid preferred language.")


def _demographic_value(field, value):
    if field == "legal_name":
        return _legal_name(value)
    if field == "birth_date":
        return _birth_date(value)
    if field == "administrative_sex":
        if not isinstance(value, str) or value not in ADMINISTRATIVE_SEX:
            raise PatientInputError("Invalid administrative sex.")
        return value
    if value is None:
        return None
    return _language(value) if field == "preferred_language" else _text(value)


def parse_changes(changes):
    """Validate a nonempty partial demographic update, including explicit nulls."""
    if not isinstance(changes, dict) or not changes or changes.keys() - DEMOGRAPHICS:
        raise PatientInputError("Unsupported demographic fields.")
    return {field: _demographic_value(field, value) for field, value in changes.items()}


def parse_registration(request):
    if not isinstance(request, dict) or not REQUIRED_FIELDS <= request.keys():
        raise PatientInputError("Required administrative fields are missing.")
    data = parse_changes(request)
    return {**data, **parse_identity(data["legal_name"], data["birth_date"])}


def closed_lifecycle_periods(practice, patient):
    import frappe

    return frappe.db.get_values(
        "Registry Lifecycle Event", {"practice": practice, "patient": patient, "operation": "reactivate_patient"},
        ["prior_cutoff", "effective_on"], for_update=True,
    )


def role_active_on(row, day, *, closed_periods=()):
    if any(str(cutoff) <= day < str(restored) for cutoff, restored in closed_periods):
        return False
    if row.get("reactivated_on") and day < str(row.reactivated_on):
        return bool(row.deactivated_on and day < str(row.deactivated_on))
    return bool(row.active) or bool(row.deactivated_on and day < str(row.deactivated_on))


def _identity_projection(row, practice_id):
    active = bool(row.active)
    if row.deactivated_on or row.reactivated_on:
        from .fact_commands import practice_calendar_day

        periods = closed_lifecycle_periods(practice_id, row.patient_id)
        active = role_active_on(row, practice_calendar_day(practice_id), closed_periods=periods)
    return {
        "patient_id": row.patient_id,
        "party_id": row.party_id,
        "office_id": row.office_id,
        "active": active,
        "revision": row.revision,
        "legal_name": json.loads(row.legal_name_json),
        "birth_date": str(row.birth_date),
    }


def find_candidates(practice_id, office_ids, identity, *, after=None, limit=25):
    """Return a current locked page in opaque patient ID order."""
    import frappe

    if not 1 <= limit <= MAX_PAGE_SIZE:
        raise ValueError("Invalid registry page limit.")
    clauses = ["patient.practice = %s", "party.legal_name_key = %s", "party.birth_date = %s"]
    params = [practice_id, identity["match_key"], identity["birth_date"]]
    if office_ids is not None:
        offices = sorted(set(office_ids))
        if not offices:
            return []
        clauses.append("patient.office IN (" + ", ".join(["%s"] * len(offices)) + ")")
        params.extend(offices)
    if after is not None:
        clauses.append("patient.name > %s")
        params.append(after)
    params.append(limit)
    rows = frappe.db.sql(
        f"SELECT {IDENTITY_PROJECTION} {PATIENT_PARTY_JOIN}"
        f" WHERE {' AND '.join(clauses)} ORDER BY patient.name ASC LIMIT %s FOR UPDATE",
        params,
        as_dict=True,
    )
    return [_identity_projection(row, practice_id) for row in rows]


def roles_for_parties(practice_id, party_ids):
    """Find patient roles for identities already authorized in the caller's projection."""
    if not party_ids:
        return []
    import frappe

    rows = frappe.db.get_values(
        "Registry Patient Role", {"practice": practice_id, "party": ["in", sorted(party_ids)]},
        "name", order_by="name asc", for_update=True,
    )
    return [row[0] for row in rows]


def nonpatient_match_ids(practice_id, identity, *, after, limit):
    """Lock a page of all matching nonpatients, including those hidden from search."""
    import frappe

    if not 1 <= limit <= MAX_PAGE_SIZE:
        raise ValueError("Invalid registry page limit.")
    params = [practice_id, identity["match_key"], identity["birth_date"]]
    continuation = ""
    if after is not None:
        continuation = " AND party.name > %s"
        params.append(after)
    params.append(limit)
    rows = frappe.db.sql(
        """SELECT party.name
             FROM `tabRegistry Party` AS party
             LEFT JOIN `tabRegistry Patient Role` AS patient
               ON patient.party = party.name AND patient.practice = party.practice
            WHERE party.practice = %s
              AND party.kind = 'person'
              AND party.legal_name_key = %s
              AND (party.birth_date = %s OR party.birth_date IS NULL)
              AND patient.name IS NULL"""
        + continuation + " ORDER BY party.name LIMIT %s FOR UPDATE",
        params,
    )
    return [row[0] for row in rows]


def get_patient(practice_id, patient_id):
    """Load and lock the current, role-scoped administrative patient projection."""
    import frappe

    rows = frappe.db.sql(
        f"""SELECT {IDENTITY_PROJECTION}, patient.practice AS practice_id,
                   patient.administrative_sex, patient.preferred_name, patient.preferred_language,
                   patient.gender_identity, patient.pronouns
              {PATIENT_PARTY_JOIN}
             WHERE patient.practice = %s AND patient.name = %s FOR UPDATE""",
        (practice_id, patient_id),
        as_dict=True,
    )
    if not rows:
        raise PatientNotFound("Patient role unavailable.")
    row = rows[0]
    identity = _identity_projection(row, practice_id)
    return {
        **identity,
        "practice_id": row.practice_id,
        "administrative_sex": row.administrative_sex,
        **{field: row[field] for field in OPTIONAL_FIELDS},
        **({"deactivated_on": str(row.deactivated_on), "deactivation_reason": row.deactivation_reason}
           if row.deactivated_on and (not row.reactivated_on or not identity["active"]) else {}),
        "guarantor": {"party_id": row.party_id, "relationship": "self"},
        "coverages": [],
    }


def _party_identity(data):
    return {
        "legal_name_json": _json(data["legal_name"]),
        "legal_name_key": data["match_key"],
        "birth_date": data["birth_date"],
    }


def create_person(practice_id, data):
    """Insert a person within the caller's authorized locked transaction."""
    import frappe

    return frappe.get_doc({
        "doctype": "Registry Party",
        "practice": practice_id,
        "kind": "person",
        **_party_identity(data),
    }).insert(ignore_permissions=True, set_name=uuid4().hex)


def create_patient(practice_id, office_id, data):
    """Create a new party and one patient role in the caller's transaction."""
    party = create_person(practice_id, data)
    return _create_patient_role(practice_id, office_id, party.name, data, new_party=True)


def reuse_patient_party(practice_id, office_id, party_id, data):
    """Add only a patient role and fill a verified missing date of birth."""
    import frappe

    if frappe.db.get_value("Registry Party", party_id, "birth_date", for_update=True) is None:
        frappe.db.set_value("Registry Party", party_id, "birth_date", data["birth_date"])
    return _create_patient_role(practice_id, office_id, party_id, data)


def _create_patient_role(practice_id, office_id, party_id, data, *, new_party=False):
    import frappe

    from .guarantors import reserve_self_number

    patient = frappe.get_doc({
        "doctype": "Registry Patient Role",
        "self_account_ref": uuid4().hex if new_party else reserve_self_number(practice_id, party_id),
        "practice": practice_id,
        "party": party_id,
        "office": office_id,
        "active": 1,
        "revision_token": uuid4().hex,
        "administrative_sex": data["administrative_sex"],
        **{field: data[field] for field in OPTIONAL_FIELDS if field in data},
    }).insert(ignore_permissions=True, set_name=uuid4().hex)
    return get_patient(practice_id, patient.name)


def update_patient(current, changes, *, expected_revision):
    """Apply a revision-checked update inside the caller's practice lock."""
    import frappe

    if current["revision"] != expected_revision:
        raise PatientRevisionConflict("Patient revision changed.")
    if any(field in changes for field in IDENTITY_FIELDS):
        identity = parse_identity(
            changes.get("legal_name", current["legal_name"]),
            changes.get("birth_date", current["birth_date"]),
        )
        frappe.db.set_value("Registry Party", current["party_id"], _party_identity(identity))
    role = {field: value for field, value in changes.items() if field not in IDENTITY_FIELDS}
    role["revision_token"] = uuid4().hex
    frappe.db.set_value("Registry Patient Role", current["patient_id"], role)
    return get_patient(current["practice_id"], current["patient_id"])
