"""Scoped guarantor discovery and staff verification for patient registration."""

import hmac
import json

import frappe

from .transport import ApiFault, opaque_id

VERIFY_CAPABILITY = "patient.identity.verify"
VERIFY_METHOD = "identity_document_and_prior_record"
ASSIGNMENT = "Registry Guarantor Assignment"
EVIDENCE = "Registry Identity Verification"


def candidates(practice, offices, identity, day, *, after=None, limit=26, party_id=None):
    """Page through nonpatient guarantors visible through an active assignment."""
    filters = [
        "party.practice = %s", "party.kind = 'person'", "party.legal_name_key = %s",
        "(party.birth_date = %s OR party.birth_date IS NULL)",
        "assignment.effective_on <= %s",
        "(assignment.effective_through IS NULL OR assignment.effective_through >= %s)",
        "existing.name IS NULL",
    ]
    args = [practice, identity["match_key"], identity["birth_date"], day, day]
    if offices is not None:
        scopes = sorted(offices)
        if not scopes:
            return []
        filters.append("patient.office IN (" + ", ".join(["%s"] * len(scopes)) + ")")
        args.extend(scopes)
    if after is not None:
        filters.append("party.name > %s")
        args.append(after)
    if party_id is not None:
        filters.append("party.name = %s")
        args.append(party_id)
    args.append(limit)
    return frappe.db.sql(
        """SELECT party.name AS party_id, party.legal_name_json, party.birth_date,
                  party.modified, MIN(patient.office) AS office_id
             FROM `tabRegistry Party` AS party
             JOIN `tabRegistry Guarantor Assignment` AS assignment
               ON assignment.practice = party.practice AND assignment.guarantor_party = party.name
             JOIN `tabRegistry Patient Role` AS patient
               ON patient.name = assignment.patient AND patient.practice = assignment.practice
             JOIN `tabRegistry Office` AS office
               ON office.name = patient.office AND office.practice = patient.practice AND office.active = 1
             LEFT JOIN `tabRegistry Patient Role` AS existing
               ON existing.party = party.name AND existing.practice = party.practice
            WHERE """ + " AND ".join(filters) + """
            GROUP BY party.name, party.legal_name_json, party.birth_date, party.modified
            ORDER BY party.name LIMIT %s""",
        args, as_dict=True,
    )


def candidate_view(row, tokens, scope, identity):
    return {
        "legal_name": json.loads(row.legal_name_json),
        "birth_date": str(row.birth_date) if row.birth_date else None,
        "role_kinds": ["guarantor"],
        "candidate_token": tokens.seal("guarantor", scope, {
            "party": row.party_id, "revision": str(row.modified),
            "identity": {field: identity[field] for field in ("match_key", "birth_date")},
        }),
    }


def resolve(practice, offices, day, tokens, scope, token):
    candidate = tokens.open(token, "guarantor", scope)
    found = candidates(
        practice, offices, candidate["identity"], day, party_id=candidate["party"], limit=1,
    )
    if not found or str(found[0].modified) != candidate["revision"]:
        raise ApiFault(409, "refresh_search")
    return candidate


def attest(actor, candidate, source_ref, tokens, evidence_id, intent_digest):
    """Record a named verifier's confirmation of matching independently checked evidence."""
    return frappe.get_doc({
        "doctype": EVIDENCE, "practice": actor.practice_id, "office": actor.office_id,
        "party": candidate["party"], "party_revision": candidate["revision"],
        "identity_fingerprint": tokens.fingerprint("guarantor-identity", candidate["identity"]),
        "method": VERIFY_METHOD, "source_ref": source_ref,
        "verifier": actor.roster_id, "verifier_role": actor.role, "intent_digest": intent_digest,
    }).insert(ignore_permissions=True, set_name=evidence_id)


def require_verified(actor, candidate, evidence_ref, tokens):
    evidence = frappe.db.get_value(
        EVIDENCE,
        {"name": opaque_id(evidence_ref), "practice": actor.practice_id, "office": actor.office_id,
         "party": candidate["party"], "party_revision": candidate["revision"], "method": VERIFY_METHOD},
        ("identity_fingerprint", "verifier", "verifier_role", "source_ref"),
        as_dict=True, for_update=True,
    )
    expected = tokens.fingerprint("guarantor-identity", candidate["identity"])
    if not evidence or not hmac.compare_digest(evidence.identity_fingerprint, expected):
        raise ApiFault(409, "action_held")
    return evidence


def assignment(patient, day):
    """Project a patient's own dated guarantor relationship, without unrelated facts."""
    found = frappe.db.sql(
        """SELECT guarantor_party AS party_id, relationship
             FROM `tabRegistry Guarantor Assignment`
            WHERE practice = %s AND patient = %s AND effective_on <= %s
              AND (effective_through IS NULL OR effective_through >= %s)
            LIMIT 2""",
        (patient["practice_id"], patient["patient_id"], day, day),
        as_dict=True,
    )
    if len(found) > 1:
        raise ApiFault(503, "temporarily_unavailable")
    return found[0] if found else patient["guarantor"]
