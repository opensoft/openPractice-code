"""Verify and replay independently anchored protections in an offline restore."""

import re
from uuid import uuid4

import frappe

from . import audit, privacy, protective_effects
from .context import RegistryActor


_QUARANTINE = "registry_recovery_quarantine"
_PATIENT = "Registry Patient Role"
_PARTY = "Registry Party"
_RECEIPT = "Registry Command Receipt"
_PATIENT_ROWS = frozenset({
    "Registry Contact Version", "Registry Coverage Version", "Registry Coverage Event",
    "Registry Guarantor Assignment", "Registry Guarantor Verification",
    "Registry Subscriber Verification", "Registry Contact Hold", "Registry Lifecycle Event",
    "Registry Retirement Evidence", "Registry Role Review Work", "Registry Own Record Review",
})
_PARTY_ROWS = frozenset({
    "Registry Guarantor Account", "Registry Communication Version", "Registry Identity Verification",
})


class RecoveryUnavailable(RuntimeError):
    """The restored site must remain closed until the recovery evidence is complete."""

    http_status_code = 503


def require_serving(**_):
    """Keep Frappe requests and worker jobs closed during recovery."""
    if frappe.conf.get(_QUARANTINE, 0) not in (0, "0"):
        frappe.flags.disable_traceback = True
        raise RecoveryUnavailable("The registry site is in recovery quarantine.")


def _authenticated_tail(practice, snapshot, expected, frames):
    """Build the entire gap-free suffix before changing rows in the restored database."""
    sequence, previous = snapshot
    operations = [(event,) for event in frames["protections"].values()]
    for frame in frames["removals"].values():
        tombstone = frame["tombstone"]
        redaction, paired = frame["events"]
        if paired != tombstone or redaction["action"] != audit._REDACTION or paired["action"] != audit._TOMBSTONE:
            raise RecoveryUnavailable("The independent removal record does not contain its signed event pair.")
        operations.append((redaction, paired))
    tail = sorted((events for events in operations if events[-1]["sequence"] > snapshot[0]),
                  key=lambda events: events[0]["sequence"])
    for events in tail:
        for event in events:
            sequence += 1
            if (event["practice_id"], event["sequence"], event["previous_digest"]) != (practice, sequence, previous):
                raise RecoveryUnavailable("The independent records do not cover the restored audit sequence.")
            previous = audit._digest(audit._master_key(), "audit-event", event)
    if (sequence, previous) != expected:
        raise RecoveryUnavailable("The independent records do not reach the required checkpoint.")
    return tail


def _replay_pair(practice, redaction, tombstone):
    patient = audit._removal_scope(tombstone)
    subject = frappe.db.get_value(
        _PATIENT, {"name": patient, "practice": practice}, "party", for_update=True,
    )
    removed_party = redaction.get("removed_party")
    if not subject or (removed_party is not None and subject != removed_party):
        raise RecoveryUnavailable("The restored patient and removal record do not match.")
    rows = [tuple(row) for row in tombstone["removed_rows"]]
    if len(rows) != len(set(rows)) or (_PATIENT, patient) not in rows:
        raise RecoveryUnavailable("The independent removal inventory is invalid.")
    if removed_party and (_PARTY, removed_party) not in rows:
        raise RecoveryUnavailable("The independent removal inventory omits the removed party.")
    for doctype, name in rows:
        if doctype in _PATIENT_ROWS:
            owner = {"practice": practice, "patient": patient}
        elif doctype in _PARTY_ROWS:
            owner = {"practice": practice, "party": subject}
        elif (doctype, name) in {(_PATIENT, patient), (_PARTY, removed_party)}:
            owner = {"practice": practice}
        elif doctype == _RECEIPT:
            owner = {"patient_id": patient}
        else:
            raise RecoveryUnavailable("The independent removal inventory contains an out-of-scope record.")
        frappe.db.delete(doctype, {"name": name, **owner})
    for ref in redaction["redactions"]:
        for doctype in (audit._VALUE, audit._KEY):
            frappe.db.delete(doctype, {"name": ref["value_id"], "practice": practice})


def _verify_current_protections(practice, events):
    current = {}
    held_work = {}
    for event in events:
        proof = event.get("protection")
        if proof and proof["kind"] == "held_work":
            for record in proof["records"]:
                held_work[record["doctype"], record["record"]] = record
        elif proof:
            current[proof["kind"], proof["record"]] = proof
            if proof["kind"] == "delivery":
                held_work.pop((privacy.HOLD, proof["record"]), None)
        elif event["action"] == "review_contact_hold":
            for subject in event["subjects"]:
                current.pop(("delivery", subject), None)
        elif event["action"] == audit._TOMBSTONE:
            for doctype, name in event.get("removed_rows", ()):
                held_work.pop((doctype, name), None)
                if doctype == privacy.HOLD:
                    current.pop(("delivery", name), None)
    for proof in current.values():
        protective_effects.apply(practice, proof, verify=True)
    for record in held_work.values():
        audit.verify_held_work(practice, record)
    return set(held_work) | {(privacy.HOLD, record) for kind, record in current if kind == "delivery"}


def _require_offline_quarantine():
    if (frappe.conf.get(_QUARANTINE) not in (1, "1")
            or getattr(frappe.local, "request", None) is not None
            or getattr(frappe.local, "job", None) is not None):
        raise RecoveryUnavailable("Registry recovery requires an offline quarantined site.")


def _trusted_checkpoint(practice_id, *, expected_sequence, expected_digest):
    if (not isinstance(practice_id, str) or not re.fullmatch(r"[A-Za-z0-9_.:-]{1,140}", practice_id)
            or type(expected_sequence) is not int or expected_sequence < 0
            or not isinstance(expected_digest, str) or not re.fullmatch(r"[a-f0-9]{64}", expected_digest)):
        raise RecoveryUnavailable("Supply the trusted practice checkpoint.")
    return expected_sequence, expected_digest


def _verified_frames(stream, practice_id, expected):
    if audit._read_checkpoint(stream, practice_id) != expected:
        raise RecoveryUnavailable("The independent anchor does not match the trusted checkpoint.")
    return audit._independent_frames(stream, practice_id)


def _frames_for(events):
    return {"removals": audit._removal_frames(events), "protections": audit._protection_frames(events)}


def _verify_restored_head(practice_id, expected, frames):
    latest, events = audit._verify_tail(practice_id, audit._GENESIS)
    if latest != expected or _frames_for(events) != frames:
        raise RecoveryUnavailable("The restored registry differs from the independently verified trail.")
    return _verify_current_protections(practice_id, events)


def capture_legacy_inventory(practice_id, *, operator_roster, expected_sequence, expected_digest):
    """Attest pre-existing work on the approved source at a separately known head."""
    if (frappe.conf.get(_QUARANTINE, 0) not in (0, "0")
            or getattr(frappe.local, "request", None) is not None
            or getattr(frappe.local, "job", None) is not None
            or not protective_effects._reference(operator_roster)):
        raise RecoveryUnavailable("Legacy inventory requires an offline source operator.")
    expected = _trusted_checkpoint(practice_id, expected_sequence=expected_sequence, expected_digest=expected_digest)
    try:
        audit._lock_practice(practice_id)
        operator = frappe.db.get_value(
            protective_effects.ROSTER, {"name": operator_roster, "practice": practice_id,
                                        "active": 1, "actor_kind": "human"}, "party_id", for_update=True,
        )
        if not operator:
            raise RecoveryUnavailable("A named practice operator is required.")
        with audit._open_anchor(audit._anchor_path(practice_id)) as stream:
            published = audit._read_checkpoint(stream, practice_id)
            latest, events = audit._verify_tail(practice_id, audit._GENESIS)
            if latest != expected:
                last = events[-1] if events else {}
                retry = (latest[0] == expected_sequence + 1 and last.get("previous_digest") == expected_digest
                         and last.get("action") == audit._HELD_WORK and last.get("source") == "site_operator"
                         and last.get("reason_code") == audit._LEGACY_INVENTORY and last.get("actor_id") == operator_roster)
                if not retry:
                    raise RecoveryUnavailable("The source differs from the trusted checkpoint.")
            frames = _frames_for([event for event in events if event["sequence"] <= published[0]])
            if published not in (expected, latest) or audit._independent_frames(stream, practice_id) != frames:
                raise RecoveryUnavailable("The source journal differs from its trusted trail.")
            known = _verify_current_protections(practice_id, events)
            inventory = audit.held_work_inventory(practice_id)
            if known - inventory or (latest != expected and known != inventory):
                raise RecoveryUnavailable("The source work inventory changed during attestation.")

        legacy = inventory - known
        if legacy:
            actor = RegistryActor(operator_roster, operator, "site_operator", practice_id, None)
            audit.record_held_work(actor, legacy, request_id=uuid4().hex, legacy_inventory=True)
            latest, _ = audit._read_chain(practice_id, latest)
        if latest != published:
            audit.commit_and_anchor(practice_id)
        else:
            frappe.db.rollback()
        return {"expected_sequence": latest[0], "expected_digest": latest[1]}
    except (audit.AuditUnavailable, KeyError, OSError, TypeError, ValueError) as error:
        frappe.db.rollback()
        raise RecoveryUnavailable("Registry source inventory failed verification.") from error
    except Exception:
        frappe.db.rollback()
        raise


def verify_recovery_ready(checkpoints):
    """Read back every practice against separately established trusted heads."""
    _require_offline_quarantine()
    if not isinstance(checkpoints, dict) or not checkpoints:
        raise RecoveryUnavailable("Supply the trusted checkpoints for all registry practices.")
    try:
        practices = frappe.get_all("Registry Practice", filters={}, fields=["name"], order_by="name asc")
        if set(checkpoints) != {row["name"] for row in practices}:
            raise RecoveryUnavailable("Trusted checkpoints do not cover every restored practice.")
        for practice_id in sorted(checkpoints):
            expected = _trusted_checkpoint(practice_id, **checkpoints[practice_id])
            audit._lock_practice(practice_id)
            with audit._open_anchor(audit._anchor_path(practice_id)) as stream:
                known = _verify_restored_head(practice_id, expected, _verified_frames(stream, practice_id, expected))
                if known != audit.held_work_inventory(practice_id):
                    raise RecoveryUnavailable("The restored work inventory is missing independent commitments.")
    except (audit.AuditUnavailable, KeyError, OSError, TypeError, ValueError) as error:
        raise RecoveryUnavailable("Registry recovery evidence failed verification.") from error
    finally:
        frappe.db.rollback()
    return {"verified_practices": len(practices)}


def replay_registry(practice_id, *, expected_sequence, expected_digest):
    """Replay signed removals, revocations and holds against an independent checkpoint.

    Invoke through the site operator's offline Bench process. The operation
    owns the SQL transaction and never clears quarantine or publishes a new
    checkpoint. Unsupported audit gaps keep the site held.
    """
    _require_offline_quarantine()
    expected = _trusted_checkpoint(practice_id, expected_sequence=expected_sequence, expected_digest=expected_digest)
    replayed = {"replayed_tombstones": [], "replayed_protections": []}
    try:
        audit._lock_practice(practice_id)
        with audit._open_anchor(audit._anchor_path(practice_id)) as stream:
            frames = _verified_frames(stream, practice_id, expected)
            snapshot, _ = audit._read_chain(practice_id, audit._GENESIS)
            tail = _authenticated_tail(practice_id, snapshot, expected, frames)
            for operation in tail:
                if len(operation) == 2:
                    _replay_pair(practice_id, *operation)
                    replayed["replayed_tombstones"].append(operation[-1]["event_id"])
                else:
                    event, = operation
                    protective_effects.validate_event(event)
                    protection = event["protection"]
                    if protection["kind"] == "held_work":
                        for record in protection["records"]:
                            audit.verify_held_work(practice_id, record)
                    else:
                        protective_effects.apply(practice_id, protection)
                    replayed["replayed_protections"].append(event["event_id"])
                for event in operation:
                    audit._insert(audit._EVENT, event["event_id"], practice=practice_id, sequence=event["sequence"],
                                  metadata=audit._json(event), event_mac=audit._digest(audit._master_key(), "audit-event", event))
            _verify_restored_head(practice_id, expected, frames)
            frappe.db.commit()
    except (audit.AuditUnavailable, KeyError, OSError, TypeError, ValueError) as error:
        frappe.db.rollback()
        raise RecoveryUnavailable("Registry recovery evidence failed verification.") from error
    except Exception:
        frappe.db.rollback()
        raise
    return {"sequence": expected_sequence, "digest": expected_digest, **replayed}


def replay_patient_removals(practice_id, *, expected_sequence, expected_digest):
    """Keep the original offline command compatible with earlier rehearsals."""
    result = replay_registry(practice_id, expected_sequence=expected_sequence, expected_digest=expected_digest)
    result.pop("replayed_protections")
    return result

