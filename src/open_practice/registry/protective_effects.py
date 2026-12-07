"""Record and restore restrictive registry decisions without exporting patient values."""

from datetime import date
import re
from uuid import uuid4

import frappe

from . import audit, privacy
from .context import RegistryActor


GRANT = "Registry Staff Grant"
ROSTER = "Registry Roster Binding"
REVOKE = "revoke_staff_grant"
HOLD_FIELDS = ("patient", "office", "recipient_party", "relationship_ref", "owner_roster",
               "role_kind", "channel_kind", "opened_on", "intent_digest")
_GRANT_FIELDS = ("roster_binding", "office", "role", "capability")
_OPEN = {"state": "Open", "reviewed_channel": None, "review_digest": None}


def _reference(value):
    return isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_.:-]{1,140}", value)


def _digest_string(value):
    return isinstance(value, str) and re.fullmatch(r"[a-f0-9]{64}", value)


def validate_event(event):
    proof = event["protection"]
    kind = proof.get("kind")
    if kind == "held_work":
        audit.validate_held_work(event)
        valid = True
    elif kind == "grant":
        valid = (set(proof) == {"kind", "record", "binding", "scope_digest"}
                 and _reference(proof["record"]) and _reference(proof["binding"])
                 and _digest_string(proof["scope_digest"]) and event["action"] == REVOKE
                 and event["subjects"] == [proof["record"], proof["binding"]]
                 and event["reason_code"] == "access_revoked" and event["source"] == "site_operator")
    elif kind == "delivery":
        scope = proof.get("scope", {})
        valid = (set(proof) == {"kind", "record", "scope", "reopened"} and set(scope) == set(HOLD_FIELDS)
                 and _digest_string(proof["record"]) and type(proof["reopened"]) is bool
                 and all(_reference(scope[field]) for field in ("patient", "office", "recipient_party", "owner_roster"))
                 and (scope["relationship_ref"] is None or _reference(scope["relationship_ref"]))
                 and scope["role_kind"] in privacy.ROLES and scope["channel_kind"] in privacy.CHANNELS
                 and date.fromisoformat(scope["opened_on"]).isoformat() == scope["opened_on"]
                 and _digest_string(scope["intent_digest"])
                 and scope["owner_roster"] == event["actor_id"] and event["office_id"] in (None, scope["office"])
                 and {proof["record"], scope["patient"], scope["recipient_party"]} <= set(event["subjects"])
                 and event["action"] == "read_patient" and event["reason_code"] == "contact_delivery"
                 and event["source"] == "staff_api")
    else:
        valid = False
    if not valid or event["values"]:
        raise audit.AuditUnavailable("Registry recovery protection evidence is invalid.")


def _grant_scope(practice, grant_id):
    row = frappe.db.get_value(GRANT, grant_id, [*_GRANT_FIELDS, "active"], as_dict=True, for_update=True)
    if row:
        binding = frappe.db.get_value(
            ROSTER, {"name": row["roster_binding"], "practice": practice},
            ["user", "party_id", "actor_kind"], as_dict=True, for_update=True,
        )
        if binding:
            scope = [practice, grant_id, [row[field] or None for field in _GRANT_FIELDS], dict(binding)]
            return row, audit._digest(audit._master_key(), "registry-revoked-grant", scope)
    raise audit.AuditUnavailable("Registry grant is outside the practice or unavailable.")


def revoke_grant(practice_id, grant_id, *, operator_roster):
    """Offline site operator command. Supply the named approver's practice roster reference."""
    if (not all(_reference(value) for value in (practice_id, grant_id, operator_roster))
            or getattr(frappe.local, "request", None) is not None
            or getattr(frappe.local, "job", None) is not None
            or frappe.conf.get("registry_recovery_quarantine", 0) not in (0, "0")):
        raise audit.AuditUnavailable("A named offline registry revocation is required.")
    try:
        audit._lock_practice(practice_id)
        approver = frappe.db.get_value(
            ROSTER, {"name": operator_roster, "practice": practice_id, "active": 1, "actor_kind": "human"},
            "party_id", for_update=True,
        )
        if not approver:
            raise audit.AuditUnavailable("The named registry revocation approver is unavailable.")
        row, digest = _grant_scope(practice_id, grant_id)
        protection = {"kind": "grant", "record": grant_id, "binding": row["roster_binding"], "scope_digest": digest}
        event_id = None
        if not row["active"]:
            _, events = audit._read_chain(practice_id, audit._GENESIS)
            event_id = next((event["event_id"] for event in reversed(events)
                             if event.get("protection") == protection), None)
        if event_id is None:
            actor = RegistryActor(operator_roster, approver, "site_operator", practice_id, row["office"] or None)
            frappe.db.set_value(GRANT, grant_id, {"active": 0})
            event_id = audit._append_event(
                actor, REVOKE, uuid4().hex, [grant_id, row["roster_binding"]], "access_revoked", {},
                source="site_operator", proof={"protection": protection},
            )
        audit.commit_and_anchor(practice_id)
    except Exception:
        frappe.db.rollback()
        raise
    return {"grant_id": grant_id, "event_id": event_id}


def record_delivery_hold(actor, work_id, *, request_id, subjects, reopened):
    row = frappe.db.get_value(
        privacy.HOLD, {"name": work_id, "practice": actor.practice_id}, list(HOLD_FIELDS),
        as_dict=True, for_update=True,
    )
    scope = _hold_scope(row)
    subjects = list(dict.fromkeys([*subjects, scope["recipient_party"]]))
    audit._append_event(actor, "read_patient", request_id, subjects, "contact_delivery", {},
                        proof={"protection": {
                            "kind": "delivery", "record": work_id, "scope": scope, "reopened": reopened,
                        }})


def _hold_scope(row):
    scope = {field: row[field] for field in HOLD_FIELDS}
    scope["opened_on"] = str(scope["opened_on"])
    scope["relationship_ref"] = scope["relationship_ref"] or None
    return scope


def apply(practice, proof, *, verify=False):
    record = proof["record"]
    if proof["kind"] == "grant":
        row, digest = _grant_scope(practice, record)
        if (row["roster_binding"] != proof["binding"] or digest != proof["scope_digest"]
                or (verify and row["active"])):
            raise audit.AuditUnavailable("Restored grant does not match the named revocation.")
        if not verify:
            frappe.db.set_value(GRANT, record, {"active": 0})
        return

    scope = proof["scope"]
    patient = frappe.db.get_value("Registry Patient Role", {"name": scope["patient"], "practice": practice},
                                 "office", for_update=True)
    recipient = frappe.db.get_value("Registry Party", {"name": scope["recipient_party"], "practice": practice},
                                   "name", for_update=True)
    owner = frappe.db.get_value(ROSTER, {"name": scope["owner_roster"], "practice": practice},
                                "name", for_update=True)
    row = frappe.db.get_value(
        privacy.HOLD, record, ["practice", *HOLD_FIELDS, *_OPEN], as_dict=True, for_update=True,
    )
    if (patient != scope["office"] or not recipient or not owner
            or (row and (row["practice"] != practice or _hold_scope(row) != scope))):
        raise audit.AuditUnavailable("Restored delivery hold is outside the recorded scope.")
    if verify:
        if not row or row["state"] != "Open" or row["reviewed_channel"] or row["review_digest"]:
            raise audit.AuditUnavailable("Restored delivery hold is no longer in force.")
    elif row:
        frappe.db.set_value(privacy.HOLD, record, _OPEN)
    else:
        audit._insert(privacy.HOLD, record, practice=practice, **scope, **_OPEN)
