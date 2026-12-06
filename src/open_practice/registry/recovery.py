"""Verify and replay independently anchored removals in an offline restore."""

import re

import frappe

from . import audit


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


def require_serving():
    """Frappe's before-request hook. Recovery does not change this setting."""
    if frappe.conf.get(_QUARANTINE, 0) not in (0, "0"):
        frappe.flags.disable_traceback = True
        raise RecoveryUnavailable("The registry site is in recovery quarantine.")


def _authenticated_tail(practice, snapshot, expected, removals):
    """Build the entire gap-free suffix before changing rows in the restored database."""
    sequence, previous = snapshot
    frames = sorted(removals.values(), key=lambda frame: frame["tombstone"]["sequence"])
    tail = []
    for frame in frames:
        tombstone = frame["tombstone"]
        if tombstone["sequence"] <= snapshot[0]:
            continue
        redaction, paired = frame["events"]
        if paired != tombstone or redaction["action"] != audit._REDACTION or paired["action"] != audit._TOMBSTONE:
            raise RecoveryUnavailable("The independent removal record does not contain its signed event pair.")
        for event in (redaction, paired):
            sequence += 1
            if (event["practice_id"], event["sequence"], event["previous_digest"]) != (practice, sequence, previous):
                raise RecoveryUnavailable("The independent removal records do not cover the restored audit sequence.")
            previous = audit._digest(audit._master_key(), "audit-event", event)
        tail.append((redaction, paired))
    if (sequence, previous) != expected:
        raise RecoveryUnavailable("The independent removal records do not reach the required checkpoint.")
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
    for event in (redaction, tombstone):
        audit._insert(
            audit._EVENT, event["event_id"], practice=practice, sequence=event["sequence"],
            metadata=audit._json(event), event_mac=audit._digest(audit._master_key(), "audit-event", event),
        )


def replay_patient_removals(practice_id, *, expected_sequence, expected_digest):
    """Replay signed removals against an independently recorded checkpoint.

    Invoke through the site operator's offline Bench process. The operation
    owns the SQL transaction and never clears quarantine or publishes a new
    checkpoint. Unsupported audit gaps keep the site held.
    """
    if (frappe.conf.get(_QUARANTINE) not in (1, "1")
            or getattr(frappe.local, "request", None) is not None):
        raise RecoveryUnavailable("Replay requires an offline quarantined registry site.")
    if (not isinstance(practice_id, str) or not re.fullmatch(r"[A-Za-z0-9_.:-]{1,140}", practice_id)
            or type(expected_sequence) is not int or expected_sequence < 0
            or not isinstance(expected_digest, str) or not re.fullmatch(r"[a-f0-9]{64}", expected_digest)):
        raise RecoveryUnavailable("Supply the trusted practice checkpoint.")
    expected = expected_sequence, expected_digest
    try:
        audit._lock_practice(practice_id)
        with audit._open_anchor(audit._anchor_path(practice_id)) as stream:
            if audit._read_checkpoint(stream, practice_id) != expected:
                raise RecoveryUnavailable("The independent anchor does not match the trusted checkpoint.")
            removals = audit._independent_removals(stream, practice_id)
            snapshot, _ = audit._read_chain(practice_id, audit._GENESIS)
            tail = _authenticated_tail(practice_id, snapshot, expected, removals)
            for pair in tail:
                _replay_pair(practice_id, *pair)
            latest, events = audit._verify_tail(practice_id, audit._GENESIS)
            if latest != expected or audit._removal_frames(events) != removals:
                raise RecoveryUnavailable("The restored registry differs from the independently verified trail.")
            frappe.db.commit()
    except (audit.AuditUnavailable, KeyError, OSError, TypeError, ValueError) as error:
        frappe.db.rollback()
        raise RecoveryUnavailable("Registry recovery evidence failed verification.") from error
    except Exception:
        frappe.db.rollback()
        raise
    return {"sequence": expected_sequence, "digest": expected_digest,
            "replayed_tombstones": [tombstone["event_id"] for _, tombstone in tail]}

