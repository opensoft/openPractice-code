"""Purpose-bound verification of another person's coverage subscriber identity."""

import frappe

from . import patients, relationship_review, same_person
from .transport import ApiFault, closed_fields, opaque_id

EVIDENCE = "Registry Subscriber Verification"
RELATIONSHIPS = {"spouse", "child", "other"}


def _identity(request):
    closed_fields(request, {"legal_name", "birth_date", "administrative_sex"}, {"party_id"})
    data = patients.parse_identity(request["legal_name"], request["birth_date"])
    sex = request["administrative_sex"]
    if not isinstance(sex, str) or sex not in patients.ADMINISTRATIVE_SEX:
        raise ApiFault(400, "invalid_request")
    projection = {"legal_name": data["legal_name"], "birth_date": data["birth_date"],
                  "administrative_sex": sex}
    return data, projection


def proposal(patient, actor, relationship, subscriber):
    if not isinstance(relationship, str) or relationship not in RELATIONSHIPS:
        raise ApiFault(400, "invalid_request")
    data, projection = _identity(subscriber)
    practice = patient["practice_id"]
    party_id = opaque_id(subscriber["party_id"]) if "party_id" in subscriber else None
    patient_parties = same_person.protected_members(practice, patient["party_id"])
    if actor.party_id in patient_parties or (
        party_id is not None
        and (party_id in patient_parties or party_id in same_person.protected_members(practice, actor.party_id))
    ):
        raise ApiFault(409, "action_held")
    revision = None
    if party_id:
        party = frappe.db.get_value(
            "Registry Party", {"practice": practice, "name": party_id, "kind": "person"},
            ("modified", "birth_date", "legal_name_key"), as_dict=True, for_update=True,
        )
        if not party or party.legal_name_key != data["match_key"] or (
            party.birth_date and str(party.birth_date) != data["birth_date"]
        ):
            raise ApiFault(409, "action_held")
        revision = str(party.modified)
    else:
        # An exact or missing-DOB match requires an explicit verified existing party.
        collision = frappe.db.sql(
            """SELECT name FROM `tabRegistry Party`
                WHERE practice = %s AND kind = 'person' AND legal_name_key = %s
                  AND (birth_date = %s OR birth_date IS NULL) LIMIT 1 FOR UPDATE""",
            (practice, data["match_key"], data["birth_date"]),
        )
        if collision:
            raise ApiFault(409, "action_held")
    return {
        "identity": data, "projection": projection, "party_id": party_id,
        "party_revision": revision, "relationship": relationship,
    }


def resolve(patient, actor, tokens, relationship, subscriber):
    if actor is None or tokens is None or "evidence_ref" not in subscriber:
        raise ApiFault(409, "action_held")
    checked = proposal(patient, actor, relationship, {
        key: value for key, value in subscriber.items() if key != "evidence_ref"
    })
    relationship_review.require(EVIDENCE, "subscriber", patient, tokens, subscriber["evidence_ref"], checked)
    party = checked["party_id"] or patients.create_person(patient["practice_id"], checked["identity"]).name
    return checked["projection"], party
