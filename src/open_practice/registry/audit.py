"""Owner-local audit chain and independent durability checkpoint."""

from contextlib import contextmanager
from datetime import datetime, timezone
from hashlib import sha256
import base64
import hmac
import json
import os
from pathlib import Path
import stat
from uuid import uuid4

import frappe


_EVENT = "Registry Audit Event"
_VALUE = "Registry Audit Value"
_KEY = "Registry Audit Key"
_FIELDS = ["name", "sequence", "event_mac", "metadata"]
_GENESIS = (0, "0" * 64)


class AuditUnavailable(RuntimeError):
    """Required audit evidence could not be verified before commit."""


class AuditOutcomeIndeterminate(RuntimeError):
    """The SQL transaction may be committed without an independent checkpoint."""


def _json(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)


def _master_key():
    try:
        key = bytes.fromhex(frappe.conf["registry_audit_key"])
        if len(key) != 32:
            raise ValueError
        return key
    except (KeyError, TypeError, ValueError):
        raise AuditUnavailable("Registry audit key is unavailable.") from None


def _digest(key, domain, value):
    return hmac.new(key, domain.encode() + b"\0" + _json(value).encode(), sha256).hexdigest()


def _lock_practice(practice_id):
    if not frappe.db.get_value("Registry Practice", practice_id, "name", for_update=True):
        raise AuditUnavailable("Registry audit scope is unavailable.")


def _insert(doctype, name, **fields):
    frappe.get_doc({"doctype": doctype, **fields}).insert(ignore_permissions=True, set_name=name)


def _event_rows(practice_id, *, sequence=None, after=None, last=False):
    filters = {"practice": practice_id}
    if sequence is not None:
        filters["sequence"] = sequence
    elif after is not None:
        filters["sequence"] = [">", after]
    return frappe.db.get_values(
        _EVENT, filters=filters, fieldname=_FIELDS, as_dict=True,
        order_by="sequence desc" if last else "sequence asc", limit=1 if last else None,
        for_update=True,
    )


def _wrap_cipher(practice_id):
    from cryptography.fernet import Fernet

    wrapping_key = hmac.digest(_master_key(), b"registry-audit-wrap\0" + practice_id.encode(), "sha256")
    return Fernet(base64.urlsafe_b64encode(wrapping_key))


def _seal_value(practice_id, value):
    from cryptography.fernet import Fernet

    value_id = uuid4().hex
    key = Fernet.generate_key()
    ciphertext = Fernet(key).encrypt(_json(value).encode()).decode()
    wrapped = _wrap_cipher(practice_id).encrypt(key).decode()
    _insert(_VALUE, value_id, practice=practice_id, ciphertext=ciphertext)
    _insert(_KEY, value_id, practice=practice_id, wrapped_key=wrapped)
    return {"value_id": value_id, "commitment": _digest(key, "audit-value", [practice_id, value_id, value])}


def _decrypt_value(practice_id, ref):
    from cryptography.fernet import Fernet, InvalidToken

    try:
        value_id = ref["value_id"]
        payload = frappe.db.get_value(_VALUE, value_id, ["practice", "ciphertext"], as_dict=True, for_update=True)
        envelope = frappe.db.get_value(_KEY, value_id, ["practice", "wrapped_key"], as_dict=True, for_update=True)
        if not payload or not envelope or payload["practice"] != practice_id or envelope["practice"] != practice_id:
            raise ValueError
        key = _wrap_cipher(practice_id).decrypt(envelope["wrapped_key"].encode())
        value = json.loads(Fernet(key).decrypt(payload["ciphertext"].encode()))
        expected = _digest(key, "audit-value", [practice_id, value_id, value])
        if not hmac.compare_digest(expected, ref["commitment"]):
            raise ValueError
        return value
    except (KeyError, TypeError, ValueError, InvalidToken):
        raise AuditUnavailable("Registry audit value failed verification.") from None


def record_event(actor, *, action, request_id, subjects, before=None, after=None, reason_code=None):
    """Append one auditable effect in the caller's current SQL transaction."""
    practice_id = actor.practice_id
    _lock_practice(practice_id)
    key = _master_key()
    rows = _event_rows(practice_id, last=True)
    last_sequence, previous_digest = (rows[0]["sequence"], rows[0]["event_mac"]) if rows else _GENESIS
    event_id = uuid4().hex
    sequence = int(last_sequence) + 1
    values = {
        label: _seal_value(practice_id, value)
        for label, value in (("before", before), ("after", after))
        if value is not None
    }
    metadata = {
        "event_id": event_id, "practice_id": practice_id, "sequence": sequence,
        "previous_digest": previous_digest, "actor_id": actor.roster_id, "role": actor.role,
        "office_id": actor.office_id, "action": action, "request_id": request_id,
        "source": "staff_api", "occurred_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        "subjects": list(subjects), "reason_code": reason_code, "values": values,
    }
    _insert(
        _EVENT, event_id, practice=practice_id, sequence=sequence,
        event_mac=_digest(key, "audit-event", metadata), metadata=_json(metadata),
    )
    return event_id


def _anchor_path(practice_id):
    location = frappe.conf.get("registry_audit_anchor_dir")
    try:
        directory = Path(location)
        if not directory.is_absolute() or not directory.is_dir():
            raise ValueError
        if os.name != "nt" and stat.S_IMODE(directory.stat().st_mode) & 0o077:
            raise ValueError
        return directory / (_digest(_master_key(), "audit-filename", practice_id) + ".jsonl")
    except (OSError, TypeError, ValueError):
        raise AuditUnavailable("Registry audit anchor is unavailable.") from None


@contextmanager
def _open_anchor(path, *, create=False):
    flags = os.O_RDWR | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    if create:
        flags |= os.O_CREAT | os.O_EXCL
    fd = os.open(path, flags, 0o600)
    with os.fdopen(fd, "r+b") as stream:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise AuditUnavailable("Registry audit anchor is unavailable.")
        if os.name == "nt":
            import msvcrt

            msvcrt.locking(fd, msvcrt.LK_LOCK, 1)
        else:
            import fcntl

            if stat.S_IMODE(info.st_mode) & 0o077:
                raise AuditUnavailable("Registry audit anchor is unavailable.")
            fcntl.flock(fd, fcntl.LOCK_EX)
        yield stream


def _append_checkpoint(stream, practice_id, checkpoint):
    sequence, digest = checkpoint
    coordinate = {"sequence": sequence, "digest": digest}
    signature = _digest(_master_key(), "audit-anchor", [practice_id, coordinate])
    stream.seek(0, os.SEEK_END)
    stream.write((_json(coordinate | {"signature": signature}) + "\n").encode())
    stream.flush()
    os.fsync(stream.fileno())


def _read_checkpoint(stream, practice_id):
    try:
        end = stream.seek(0, os.SEEK_END)
        stream.seek(max(0, end - 4096))
        tail = stream.read()
        if not tail.endswith(b"\n"):
            raise ValueError
        fields = json.loads(tail[:-1].rsplit(b"\n", 1)[-1])
        signature = fields.pop("signature")
        expected = _digest(_master_key(), "audit-anchor", [practice_id, fields])
        if not hmac.compare_digest(expected, signature):
            raise ValueError
        return fields["sequence"], fields["digest"]
    except (KeyError, TypeError, ValueError):
        raise AuditUnavailable("Registry audit anchor failed verification.") from None


def initialize_practice_anchor(practice_id):
    """Provision an anchor explicitly for a practice with no previous trail."""
    _lock_practice(practice_id)
    path = _anchor_path(practice_id)
    try:
        if path.exists():
            with _open_anchor(path) as stream:
                _read_checkpoint(stream, practice_id)
            return
        if _event_rows(practice_id, last=True):
            raise AuditUnavailable("An existing audit trail requires its original anchor.")
        with _open_anchor(path, create=True) as stream:
            _append_checkpoint(stream, practice_id, _GENESIS)
        if os.name != "nt":
            directory_fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
    except OSError:
        raise AuditUnavailable("Registry audit anchor is unavailable.") from None


def _verify_event(practice_id, row, expected_sequence, *, previous=None, verify_values=True):
    try:
        metadata = json.loads(row["metadata"])
        signature = _digest(_master_key(), "audit-event", metadata)
        if (
            not hmac.compare_digest(signature, row["event_mac"])
            or metadata["event_id"] != row["name"]
            or metadata["practice_id"] != practice_id
            or metadata["sequence"] != expected_sequence
            or int(row["sequence"]) != expected_sequence
            or (previous is not None and metadata["previous_digest"] != previous)
        ):
            raise ValueError
        if verify_values:
            for ref in metadata["values"].values():
                _decrypt_value(practice_id, ref)
        return row["event_mac"]
    except (AttributeError, KeyError, TypeError, ValueError):
        raise AuditUnavailable("Registry audit event failed verification.") from None


def read_event_after(practice_id, event_id, *, action, subjects):
    """Read an authenticated payload for a previously scoped internal command."""
    row = frappe.db.get_value(
        _EVENT, {"name": event_id, "practice": practice_id},
        ["name", "sequence", "event_mac", "metadata"], as_dict=True, for_update=True,
    )
    if not row:
        raise AuditUnavailable("Registry audit event is unavailable.")
    _verify_event(practice_id, row, int(row["sequence"]), verify_values=False)
    metadata = json.loads(row["metadata"])
    after = metadata["values"].get("after")
    if metadata["action"] != action or metadata["subjects"] != subjects or not after:
        raise AuditUnavailable("Registry audit event does not match the requested command.")
    return _decrypt_value(practice_id, after)


def _verify_tail(practice_id, checkpoint):
    sequence, previous_digest = checkpoint
    if sequence:
        rows = _event_rows(practice_id, sequence=sequence)
        if len(rows) != 1 or _verify_event(practice_id, rows[0], sequence, verify_values=False) != previous_digest:
            raise AuditUnavailable("Registry audit trail differs from the independent anchor.")
    for row in _event_rows(practice_id, after=sequence):
        sequence += 1
        previous_digest = _verify_event(practice_id, row, sequence, previous=previous_digest)
    return sequence, previous_digest


def commit_and_anchor(practice_id):
    """Verify pending evidence, commit MariaDB, then synchronize the anchor.

    Keep the independent file locked across commit and publish. The practice
    row lock is acquired first and no SQL is issued after commit under the
    file lock. An unanchored but valid tail can be replayed on the same key.
    """
    _lock_practice(practice_id)
    committed = False
    try:
        with _open_anchor(_anchor_path(practice_id)) as stream:
            checkpoint = _read_checkpoint(stream, practice_id)
            latest = _verify_tail(practice_id, checkpoint)
            try:
                frappe.db.commit()
            except Exception:
                raise AuditOutcomeIndeterminate("Registry audit confirmation is pending.") from None
            committed = True
            if latest != checkpoint:
                _append_checkpoint(stream, practice_id, latest)
    except OSError:
        if committed:
            raise AuditOutcomeIndeterminate("Registry audit confirmation is pending.") from None
        raise AuditUnavailable("Registry audit anchor is unavailable.") from None


def verify_practice(practice_id):
    """Verify the full trail and require the independently published head."""
    _lock_practice(practice_id)
    try:
        with _open_anchor(_anchor_path(practice_id)) as stream:
            checkpoint = _read_checkpoint(stream, practice_id)
            latest = _verify_tail(practice_id, _GENESIS)
            if latest != checkpoint:
                raise AuditUnavailable("Registry audit trail differs from the independent anchor.")
            return latest[0]
    except OSError:
        raise AuditUnavailable("Registry audit anchor is unavailable.") from None
