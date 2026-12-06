"""Purpose-bound verification of another person's coverage subscriber identity."""

import hmac

import frappe

from . import patients
from .guarantor_registration import VERIFY_CAPABILITY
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
    if actor.party_id == patient["party_id"] or (party_id is not None and party_id in {
        patient["party_id"], actor.party_id,
    }):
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


def attest(patient, actor, tokens, evidence_id, intent, checked, source):
    return frappe.get_doc({
        "doctype": EVIDENCE, "practice": patient["practice_id"], "office": patient["office_id"],
        "patient": patient["patient_id"], "patient_revision": patient["revision"],
        "proposal_digest": tokens.fingerprint("subscriber-proposal", checked),
        "intent_digest": intent, "source_ref": source,
        "verifier": actor.roster_id, "verifier_role": actor.role,
    }).insert(ignore_permissions=True, set_name=evidence_id)


def resolve(patient, actor, tokens, relationship, subscriber):
    if actor is None or tokens is None or "evidence_ref" not in subscriber:
        raise ApiFault(409, "action_held")
    reference = opaque_id(subscriber["evidence_ref"])
    evidence = frappe.db.get_value(
        EVIDENCE,
        {"name": reference, "practice": patient["practice_id"], "patient": patient["patient_id"],
         "office": patient["office_id"], "patient_revision": patient["revision"]},
        "proposal_digest", for_update=True,
    )
    if not evidence:
        raise ApiFault(409, "action_held")
    checked = proposal(patient, actor, relationship, {
        key: value for key, value in subscriber.items() if key != "evidence_ref"
    })
    if not hmac.compare_digest(evidence, tokens.fingerprint("subscriber-proposal", checked)):
        raise ApiFault(409, "action_held")
    party = checked["party_id"] or patients.create_person(patient["practice_id"], checked["identity"]).name
    return checked["projection"], party
