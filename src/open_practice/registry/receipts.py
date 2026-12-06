"""Replay receipts without retaining protected response or request values."""

import hmac

import frappe

from .transport import ApiFault, opaque_id


TYPE = "Registry Command Receipt"


def lookup(tokens, actor, operation: str, key, intent: dict):
    key = opaque_id(key)
    name = tokens.fingerprint("command-key", [actor.practice_id, actor.roster_id, operation, key])
    digest = tokens.fingerprint("command-intent", intent)
    saved = frappe.db.get_value(TYPE, name, ["intent_digest", "patient_id"], as_dict=True, for_update=True)
    if saved and not hmac.compare_digest(saved["intent_digest"], digest):
        raise ApiFault(409, "idempotency_conflict")
    return name, digest, saved["patient_id"] if saved else None


def record(name: str, digest: str, patient_id: str, *, result_ref=None) -> None:
    frappe.get_doc(
        {"doctype": TYPE, "intent_digest": digest, "patient_id": patient_id,
         **({"result_ref": result_ref} if result_ref is not None else {})}
    ).insert(set_name=name, ignore_permissions=True)
