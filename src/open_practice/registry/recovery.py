"""Verify and replay independently anchored protections in an offline restore."""

from contextlib import ExitStack, contextmanager
from datetime import datetime, timezone
import hmac
import json
import os
from pathlib import Path
import re
from shlex import quote
import stat
from subprocess import DEVNULL, PIPE, run
from tempfile import NamedTemporaryFile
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


def _database_backup_key():
    if (getattr(frappe.local, "request", None) is not None
            or getattr(frappe.local, "job", None) is not None):
        raise RecoveryUnavailable("Database backup checks require an offline site operator.")
    key = frappe.conf.get("backup_encryption_key")
    if not isinstance(key, str) or not key or any(character in key for character in "\r\n\x00"):
        raise RecoveryUnavailable("Configure the database backup encryption key.")
    return key


def check_database_backup_settings():
    """Check the selected site's inputs before invoking native Frappe backup."""
    key = _database_backup_key()
    if frappe.get_system_settings("encrypt_backup") not in (1, "1"):
        raise RecoveryUnavailable("Enable database backup encryption on this site.")
    # Frappe v15 passes the configured value unquoted as a GnuPG option argument.
    if key.startswith("-") or quote(key) != key:
        raise RecoveryUnavailable("The backup key is incompatible with native Frappe backup.")
    return {"encryption": "configured"}


def verify_database_backup_encryption(path):
    """Authenticate the encrypted bytes without writing the decrypted backup."""
    key = _database_backup_key()
    try:
        archive = Path(path)
        if not archive.is_absolute() or not archive.is_file():
            raise ValueError
        result = run(
            ["gpg", "--no-options", "--batch", "--no-tty", "--pinentry-mode", "loopback",
             "--no-symkey-cache", "--passphrase-fd", "0", "--status-fd", "2", "--decrypt", "--", str(archive)],
            input=(key + "\n").encode(), stdout=DEVNULL, stderr=PIPE,
        )
    except (OSError, TypeError, ValueError):
        raise RecoveryUnavailable("Encrypted database backup verification could not run.") from None
    statuses = result.stderr.splitlines()
    encryption = next((line.split() for line in statuses if line.startswith(b"[GNUPG:] DECRYPTION_INFO ")), [])
    authenticated = b"[GNUPG:] GOODMDC" in statuses or (
        len(encryption) == 5 and encryption[4] in {b"1", b"2", b"3"}
    )
    if (result.returncode or b"[GNUPG:] DECRYPTION_OKAY" not in statuses
            or len(encryption) < 4 or encryption[3] not in {b"7", b"8", b"9"} or not authenticated):
        raise RecoveryUnavailable("The database backup did not authenticate as AES-encrypted OpenPGP.")
    return {"encryption": "verified"}


def _valid_release(state):
    if not isinstance(state, dict):
        return False
    try:
        receipt = dict(state)
        signature = receipt.pop("signature")
        return (receipt["version"] == 1 and receipt["site"] == frappe.local.site
                and hmac.compare_digest(signature, audit._digest(audit._master_key(), "registry-recovery-release", receipt)))
    except (AttributeError, audit.AuditUnavailable, KeyError, TypeError, ValueError):
        return False


def is_serving():
    state = frappe.conf.get(_QUARANTINE, 0)
    return state in (0, "0") or _valid_release(state)


def require_serving(**_):
    """Keep Frappe requests and worker jobs closed during recovery."""
    if not is_serving():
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
    if (not is_serving()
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


@contextmanager
def _verified_recovery(checkpoints):
    _require_offline_quarantine()
    if not isinstance(checkpoints, dict) or not checkpoints:
        raise RecoveryUnavailable("Supply the trusted checkpoints for all registry practices.")
    try:
        practices = frappe.get_all("Registry Practice", filters={}, fields=["name"], order_by="name asc")
        if set(checkpoints) != {row["name"] for row in practices}:
            raise RecoveryUnavailable("Trusted checkpoints do not cover every restored practice.")
        expected = {
            practice_id: _trusted_checkpoint(practice_id, **checkpoints[practice_id])
            for practice_id in sorted(checkpoints)
        }
        for practice_id in expected:
            audit._lock_practice(practice_id)
        with ExitStack() as anchors:
            for practice_id, head in expected.items():
                stream = anchors.enter_context(audit._open_anchor(audit._anchor_path(practice_id)))
                known = _verify_restored_head(practice_id, head, _verified_frames(stream, practice_id, head))
                if known != audit.held_work_inventory(practice_id):
                    raise RecoveryUnavailable("The restored work inventory is missing independent commitments.")
            yield len(practices)
    except (audit.AuditUnavailable, KeyError, OSError, TypeError, ValueError) as error:
        raise RecoveryUnavailable("Registry recovery evidence failed verification.") from error
    finally:
        frappe.db.rollback()


def verify_recovery_ready(checkpoints):
    """Read back every practice against separately established trusted heads."""
    with _verified_recovery(checkpoints) as verified:
        return {"verified_practices": verified}


def _publish_release(receipt):
    from frappe.utils.synchronization import filelock

    path = Path(frappe.get_site_path("site_config.json"))
    with filelock("site_config"):
        original = path.lstat()
        if not stat.S_ISREG(original.st_mode):
            raise RecoveryUnavailable("Recovery release requires a regular site configuration file.")
        configuration = json.loads(path.read_text(encoding="utf-8"))
        if configuration.get(_QUARANTINE) not in (1, "1"):
            raise RecoveryUnavailable("The recorded quarantine changed before release.")
        configuration[_QUARANTINE] = receipt
        temporary = None
        try:
            with NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as stream:
                temporary = Path(stream.name)
                info = os.fstat(stream.fileno())
                if hasattr(os, "chown") and (info.st_uid, info.st_gid) != (original.st_uid, original.st_gid):
                    os.chown(temporary, original.st_uid, original.st_gid)
                temporary.chmod(stat.S_IMODE(original.st_mode))
                json.dump(configuration, stream, indent=1, sort_keys=True)
                stream.write("\n")
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, path)
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)
    frappe.conf[_QUARANTINE] = receipt


def release_recovery(checkpoints, *, approval_ref):
    """Apply the authorized offline release after rechecking every source head."""
    if not protective_effects._reference(approval_ref):
        raise RecoveryUnavailable("Supply the recorded release approval reference.")
    with _verified_recovery(checkpoints) as verified:
        result = {"verified_practices": verified, "approval_ref": approval_ref}
        receipt = {
            **result, "version": 1, "site": frappe.local.site,
            "checkpoint_digest": audit._digest(audit._master_key(), "registry-recovery-heads", checkpoints),
            "released_at": datetime.now(timezone.utc).isoformat(),
        }
        receipt["signature"] = audit._digest(audit._master_key(), "registry-recovery-release", receipt)
        try:
            _publish_release(receipt)
        except OSError as error:
            raise RecoveryUnavailable("The verified release could not be written to the site.") from error
        return result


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

