"""Patient, office and version binding for attributable relationship verification."""

import hmac

import frappe

from .transport import ApiFault, opaque_id


def scope(patient):
    return {
        "practice": patient["practice_id"], "office": patient["office_id"],
        "patient": patient["patient_id"], "patient_revision": patient["revision"],
    }


def attest(doctype, purpose, patient, actor, tokens, evidence_id, intent, checked, source):
    return frappe.get_doc({
        "doctype": doctype, **scope(patient),
        "proposal_digest": tokens.fingerprint(purpose + "-proposal", checked),
        "intent_digest": intent, "source_ref": source,
        "verifier": actor.roster_id, "verifier_role": actor.role,
    }).insert(ignore_permissions=True, set_name=evidence_id)


def require(doctype, purpose, patient, tokens, evidence_ref, checked):
    evidence = frappe.db.get_value(
        doctype, {"name": opaque_id(evidence_ref), **scope(patient)},
        "proposal_digest", for_update=True,
    )
    if not evidence or not hmac.compare_digest(evidence, tokens.fingerprint(purpose + "-proposal", checked)):
        raise ApiFault(409, "action_held")
