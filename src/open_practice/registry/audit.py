"""Owner-local audit chain and independent durability checkpoint."""

from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, datetime, timezone
from hashlib import sha256
import base64
import hmac
import json
import os
from pathlib import Path
import re
import stat
from uuid import uuid4

import frappe

from .context import RegistryActor


_EVENT = "Registry Audit Event"
_VALUE = "Registry Audit Value"
_KEY = "Registry Audit Key"
_FIELDS = ["name", "sequence", "event_mac", "metadata"]
_GENESIS = (0, "0" * 64)
_REDACTION = "redact_patient_audit"
_TOMBSTONE = "tombstone_patient"
_REMOVAL_ACTIONS = {_REDACTION, _TOMBSTONE}
_REMOVAL_REASON = "recorded_in_error"
_BACKUP_BOUNDARY = "age_out_on_backup_schedule"
_HELD_WORK = "checkpoint_held_work"
_LEGACY_INVENTORY = "legacy_hold_inventory"
_HELD_WORK_FIELDS = {
    "Registry Contact Hold": (
        "patient", "office", "recipient_party", "relationship_ref", "owner_roster", "role_kind", "channel_kind",
        "opened_on", "intent_digest", "state", "reviewed_channel", "review_digest",
    ),
    "Registry Patient Role Hold": ("party", "linked_patient", "owner_roster", "due_at", "state"),
    "Registry Duplicate Work": (
        "duplicate_patient", "staying_patient", "kind", "reason_code", "owner_roster", "state", "due_at",
    ),
    "Registry Role Review Work": ("patient", "office", "source_event", "role_kind", "role_ref", "owner_roster",
                                  "state", "due_at"),
    "Registry Same Person Edge": (
        "party_a", "party_b", "opened_at", "ended_at", "end_reason", "end_signer", "end_signer_party", "end_event",
        "signer", "evidence_ref", "review", "revision",
    ),
    "Registry Split Review": ("edge", "ending_review", "owner_roster", "due_at", "state", "pair_count", "revision"),
    "Registry Pair Protection": (
        "split_review", "party_a", "party_b", "state", "charge_state", "signer", "decision_event", "decision_digest",
    ),
    "Registry Charge Reconciliation": (
        "patient_a", "patient_b", "service_on", "fact_ref", "kind", "owner_roster", "state", "filing_on",
        "escalated_on", "audit_event",
    ),
    "Registry Owner Notice Work": (
        "review", "recipient_party", "owner_roster", "status", "notice_event", "due_at", "attempt_id", "dispatch_event",
    ),
    "Registry Boundary Intent": ("patient", "kind", "source_event", "audit_event"),
    "Registry Gateway Handoff": (
        "duplicate_patient", "staying_patient", "effective_on", "owner_roster", "binding_event",
        "request_intent", "request_digest", "revocation_intent", "revocation_digest",
    ),
}


class AuditUnavailable(RuntimeError):
    """Required audit evidence could not be verified before commit."""


class AuditOutcomeIndeterminate(RuntimeError):
    """The SQL transaction may be committed without an independent checkpoint."""


def _json(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)


def _read_mounted_key(path):
    location = Path(path)
    if not location.is_absolute():
        raise ValueError
    # A secret mount can rotate through symlinks. Check the opened file, not the path.
    flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
    with os.fdopen(os.open(location, flags), "rb") as stream:
        mode = os.fstat(stream.fileno()).st_mode
        if not stat.S_ISREG(mode) or (os.name != "nt" and mode & (stat.S_IWGRP | stat.S_IXGRP | stat.S_IRWXO)):
            raise ValueError
        content = stream.read(67)
    key = content.decode("ascii").strip()
    if len(content) > 66 or len(key) != 64:
        raise ValueError
    return key


def _master_key():
    try:
        path = frappe.conf.get("registry_audit_key_file")
        value = _read_mounted_key(path) if path is not None else frappe.conf["registry_audit_key"]
        key = bytes.fromhex(value)
        if len(key) != 32:
            raise ValueError
        return key
    except (KeyError, OSError, TypeError, ValueError):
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


def record_event(actor, *, action, request_id, subjects, before=None, after=None, reason_code=None, value_owner=None):
    """Append one auditable effect in the caller's current SQL transaction."""
    practice_id = actor.practice_id
    _lock_practice(practice_id)
    subjects = list(subjects)
    if action in _REMOVAL_ACTIONS or action == _HELD_WORK or (value_owner is not None and value_owner not in subjects):
        raise AuditUnavailable("Registry audit scope is unavailable.")
    values = {
        label: _seal_value(practice_id, value)
        for label, value in (("before", before), ("after", after))
        if value is not None
    }
    if value_owner is not None:
        for ref in values.values():
            ref["owner"] = value_owner
    return _append_event(actor, action, request_id, subjects, reason_code, values)


@dataclass(frozen=True, slots=True)
class PortalViewer:
    """An audit reference for a prepared response. This conveys no access rights."""

    practice_id: str
    office_id: str
    roster_id: str  # Activation or membership digest, or the independent guest grant ID.
    kind: str

    @property
    def role(self):
        return {"activation": "portal_patient", "membership": "portal_facility",
                "visit": "portal_guest", "payment": "portal_guest"}[self.kind]


_PORTAL_RESPONSES = {
    "staff": {"staff_list", "staff_detail", "invitation", "verification"},
    "activation": {"record", "statement", "receipt", "calendar"},
    "membership": {"facility_roster"},
    "visit": {"guest_visit"},
    "payment": {"guest_payment"},
}


def record_portal_response(actor: RegistryActor | PortalViewer, *, practice_id, office_id, action, subjects):
    """Record the authorized response before the caller commits and anchors it.

    The caller supplies resolved references under its practice lock. Multiple
    reads can prepare one response. Preparation does not imply delivery.
    """
    if (not isinstance(actor, (RegistryActor, PortalViewer)) or not practice_id or not office_id
            or (actor.practice_id, actor.office_id) != (practice_id, office_id)
            or not isinstance(actor.roster_id, str) or not actor.roster_id):
        raise AuditUnavailable("Portal audit scope is unavailable.")
    if isinstance(actor, RegistryActor):
        kind = "staff"
        if not actor.role or actor.role in {"portal_patient", "portal_guest", "portal_facility"}:
            raise AuditUnavailable("Portal staff role is unavailable.")
    else:
        kind = actor.kind
        pattern = r"[A-Za-z0-9_-]{32}" if kind in ("visit", "payment") else r"[0-9a-f]{64}"
        if not isinstance(kind, str) or kind == "staff" or not re.fullmatch(pattern, actor.roster_id):
            raise AuditUnavailable("Portal viewer reference is unavailable.")
    if (not isinstance(action, str) or action not in _PORTAL_RESPONSES.get(kind, ())
            or not isinstance(subjects, (list, tuple))
            or not subjects or any(not isinstance(key, str) or not key.strip() for key in subjects)
            or len(set(subjects)) != len(subjects)
            or (action not in ("staff_list", "verification", "facility_roster") and len(subjects) != 1)):
        raise AuditUnavailable("Portal response is unavailable.")
    _lock_practice(practice_id)
    return _append_event(actor, "portal_" + action, uuid4().hex, list(subjects),
                         "prepared", {}, source="patient_portal")


def _held_work_digest(practice, doctype, record):
    fields = _HELD_WORK_FIELDS[doctype]
    row = frappe.db.get_value(doctype, {"practice": practice, "name": record}, list(fields),
                             as_dict=True, for_update=True)
    if not row:
        raise AuditUnavailable("The held work record is missing from the practice.")
    values = [str(row[field]) if isinstance(row[field], date) else row[field] for field in fields]
    return _digest(_master_key(), "registry-held-work", [practice, doctype, record, values])


def held_work_inventory(practice_id):
    return {
        (doctype, row["name"])
        for doctype in _HELD_WORK_FIELDS
        for row in frappe.db.get_values(doctype, filters={"practice": practice_id}, fieldname=["name"],
                                        as_dict=True, for_update=True, order_by="name asc", limit=None)
    }


def record_held_work(actor, records, *, request_id, legacy_inventory=False):
    """Anchor exact work state while keeping operational values in the protected database."""
    _lock_practice(actor.practice_id)
    work = [{
        "doctype": doctype, "record": record, "digest": _held_work_digest(actor.practice_id, doctype, record),
    } for doctype, record in sorted(set(records))]
    reason, source = (_LEGACY_INVENTORY, "site_operator") if legacy_inventory else (None, "staff_api")
    return _append_event(actor, _HELD_WORK, request_id, [row["record"] for row in work], reason, {},
                         proof={"protection": {"kind": "held_work", "records": work}}, source=source)


@dataclass(frozen=True)
class ChargeIntake:
    """The roster member owns resulting work. Only the integration performed the read."""

    practice_id: str
    office_id: str
    roster_id: str
    role = "ehr_charge_intake"


def _valid_origin(event, records):
    if event["source"] == "integration":
        return (event["reason_code"] is None and event.get("actor_id") == event.get("role") == ChargeIntake.role
                and all(row["doctype"] == "Registry Charge Reconciliation" for row in records))
    return (event["reason_code"], event["source"]) in {(None, "staff_api"), (_LEGACY_INVENTORY, "site_operator")}


def validate_held_work(event):
    proof = event["protection"]
    records = proof["records"]
    if (set(proof) != {"kind", "records"} or event["action"] != _HELD_WORK
            or not isinstance(records, list) or not records
            or any(set(row) != {"doctype", "record", "digest"} or row["doctype"] not in _HELD_WORK_FIELDS
                   or not re.fullmatch(r"[A-Za-z0-9_.:-]{1,140}", row["record"])
                   or not re.fullmatch(r"[a-f0-9]{64}", row["digest"]) for row in records)
            or not _valid_origin(event, records)
            or event["subjects"] != [row["record"] for row in records]
            or len({(row["doctype"], row["record"]) for row in records}) != len(records)):
        raise AuditUnavailable("Held work evidence is invalid.")


def verify_held_work(practice, record):
    actual = _held_work_digest(practice, record["doctype"], record["record"])
    if not hmac.compare_digest(actual, record["digest"]):
        raise AuditUnavailable(f"{record['doctype']} work differs from its independent checkpoint.")


def _append_event(actor, action, request_id, subjects, reason_code, values, *, proof=None, source="staff_api"):
    practice_id = actor.practice_id
    key = _master_key()
    rows = _event_rows(practice_id, last=True)
    last_sequence, previous_digest = (rows[0]["sequence"], rows[0]["event_mac"]) if rows else _GENESIS
    event_id = uuid4().hex
    sequence = int(last_sequence) + 1
    actor_id = actor.roster_id
    if isinstance(actor, ChargeIntake):
        actor_id, source = ChargeIntake.role, "integration"
    metadata = {
        "event_id": event_id, "practice_id": practice_id, "sequence": sequence,
        "previous_digest": previous_digest, "actor_id": actor_id, "role": actor.role,
        "office_id": actor.office_id, "action": action, "request_id": request_id,
        "source": source, "occurred_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        "subjects": subjects, "reason_code": reason_code, "values": values,
        **(proof or {}),
    }
    _insert(
        _EVENT, event_id, practice=practice_id, sequence=sequence,
        event_mac=_digest(key, "audit-event", metadata), metadata=_json(metadata),
    )
    return event_id


def patient_removal_values(practice, patient_id, *, removed_party=None):
    """Resolve current ownership under the practice lock before destructive writes."""
    _, events = _read_chain(practice, _GENESIS)
    grounded = _verify_contents(practice, events)
    scopes = {patient_id} | ({removed_party} if removed_party else set())
    if any(event["action"] == _TOMBSTONE and patient_id in event["subjects"] for event in events) or any(
        not scopes.isdisjoint(target["subjects"]) and not target["ref"].get("owner") for target in grounded.values()
    ):
        raise AuditUnavailable("Patient audit ownership could not be established.")
    return {key: target for key, target in grounded.items() if target["ref"].get("owner") in scopes}


def redact_removed_patient(actor, patient_id, *, expected_values, request_id, removed_party=None,
                           removed_rows=None, removal_scope=None, receipt_office=None):
    """Erase explicitly scoped audit values after a guarded removal in the same transaction."""
    practice = actor.practice_id
    _lock_practice(practice)
    _require_patient_absent(patient_id)
    _require_party_absent(removed_party)
    current = patient_removal_values(practice, patient_id, removed_party=removed_party)
    if sorted(expected_values) != sorted(current):
        raise AuditUnavailable("The approved patient audit scope differs from the current scope.")
    redactions = []
    for value_id, target in sorted(current.items()):
        redactions.append({
            "event_id": target["event_id"], "label": target["label"], "value_id": value_id,
            "commitment": target["ref"]["commitment"],
        })
        for doctype in (_VALUE, _KEY):
            frappe.db.delete(doctype, {"practice": practice, "name": value_id})
    redaction_id = _append_event(
        actor, _REDACTION, request_id, [patient_id], _REMOVAL_REASON, {},
        proof={"redactions": redactions, **({"removed_party": removed_party} if removed_party else {})},
    )
    tombstone_id = _append_event(
        actor, _TOMBSTONE, request_id, [patient_id], _REMOVAL_REASON, {},
        proof={
            "redaction_id": redaction_id, "backup_copies": _BACKUP_BOUNDARY,
            **({"removed_rows": removed_rows, "removal_scope": removal_scope, "receipt_office": receipt_office}
               if removal_scope is not None else {}),
        },
    )
    return {"redaction_id": redaction_id, "tombstone_id": tombstone_id, "backup_copies": _BACKUP_BOUNDARY}


def removal_receipt(practice, patient_id, tombstone_id, *, roster_id):
    row = frappe.db.get_value(_EVENT, {"name": tombstone_id, "practice": practice},
                              _FIELDS, as_dict=True, for_update=True)
    if not row:
        raise AuditUnavailable("Registry patient removal receipt is unavailable.")
    event = _verify_event(practice, row, int(row["sequence"]))
    if event["action"] != _TOMBSTONE or event["subjects"] != [patient_id] or event["actor_id"] != roster_id:
        raise AuditUnavailable("Registry patient removal receipt scope is invalid.")
    return event["receipt_office"], {
        "patient_id": patient_id, "tombstone_id": tombstone_id,
        "backup_copies": event["backup_copies"], "removal_scope": event["removal_scope"],
    }


def _anchor_directory():
    location = frappe.conf.get("registry_audit_anchor_dir")
    try:
        directory = Path(location)
        if not directory.is_absolute() or not directory.is_dir():
            raise ValueError
        if os.name != "nt" and stat.S_IMODE(directory.stat().st_mode) & 0o077:
            raise ValueError
        return directory
    except (OSError, TypeError, ValueError):
        raise AuditUnavailable("Registry audit anchor is unavailable.") from None


def _anchor_path(practice_id):
    return _anchor_directory() / (_digest(_master_key(), "audit-filename", practice_id) + ".jsonl")


def verify_audit_configuration():
    """Report local readiness without opening a journal or returning key or path values."""
    _master_key()
    if not os.access(_anchor_directory(), os.R_OK | os.W_OK | os.X_OK):
        raise AuditUnavailable("Registry audit anchor is unavailable.")
    key_source = "mounted_file" if frappe.conf.get("registry_audit_key_file") is not None else "site_config"
    return {"key_source": key_source, "anchor_access": "private_writable"}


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


def _append_checkpoint(stream, practice_id, checkpoint, *, removals=None, protections=None):
    sequence, digest = checkpoint
    coordinate = {"sequence": sequence, "digest": digest}
    if removals:
        coordinate["removals"] = removals
    if protections:
        coordinate["protections"] = protections
    signature = _digest(_master_key(), "audit-anchor", [practice_id, coordinate])
    stream.seek(0, os.SEEK_END)
    stream.write((_json(coordinate | {"signature": signature}) + "\n").encode())
    stream.flush()
    os.fsync(stream.fileno())


def _verified_checkpoint(line, practice_id):
    fields = json.loads(line)
    signature = fields.pop("signature")
    expected = _digest(_master_key(), "audit-anchor", [practice_id, fields])
    if not hmac.compare_digest(expected, signature):
        raise ValueError
    return fields


def _read_checkpoint(stream, practice_id):
    try:
        end = stream.seek(0, os.SEEK_END)
        if end < 1:
            raise ValueError
        stream.seek(end - 1)
        if stream.read(1) != b"\n":
            raise ValueError
        chunks = []
        position = end - 1
        while position:
            start = max(0, position - 4096)
            stream.seek(start)
            _, separator, chunk = stream.read(position - start).rpartition(b"\n")
            chunks.append(chunk)
            if separator:
                break
            position = start
        fields = _verified_checkpoint(b"".join(reversed(chunks)), practice_id)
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


def _verify_event(practice_id, row, expected_sequence, *, previous=None):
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
        return metadata
    except (AttributeError, KeyError, TypeError, ValueError):
        raise AuditUnavailable("Registry audit event failed verification.") from None


def lifecycle_in_order(practice_id, patient_id, rows):
    """Use the practice's signed append order, including when two acts share an effective day."""
    if not rows:
        return []
    by_event = {row.audit_ref: row for row in rows}
    if len(by_event) != len(rows) or not all(by_event):
        raise AuditUnavailable("Ambiguous lifecycle audit references.")
    events = frappe.db.get_values(
        _EVENT, filters={"practice": practice_id, "name": ["in", list(by_event)]}, fieldname=_FIELDS,
        as_dict=True, order_by="sequence asc", limit=None, for_update=True,
    )
    if len(events) != len(rows):
        raise AuditUnavailable("Lifecycle audit reference unavailable.")
    ordered = []
    for event in events:
        metadata = _verify_event(practice_id, event, event["sequence"])
        row = by_event[event["name"]]
        if (metadata.get("subjects", [])[:2] != [row.name, patient_id]
                or metadata.get("action") != row.operation or metadata.get("reason_code") != (row.reason_code or None)):
            raise AuditUnavailable("Lifecycle audit scope differs from the requested history.")
        ordered.append(row)
    return ordered


def _own_proposals(practice_id, reviews):
    """Authenticate a page of proposals without decrypting any patient values."""
    if not reviews:
        return {}
    by_event = {review.proposal_event: review for review in reviews}
    if len(by_event) != len(reviews) or not all(by_event):
        raise AuditUnavailable("Ambiguous own-record proposal references.")
    events = frappe.db.get_values(
        _EVENT, filters={"practice": practice_id, "name": ["in", list(by_event)]}, fieldname=_FIELDS,
        as_dict=True, order_by="sequence asc", limit=None, for_update=True,
    )
    if len(events) != len(reviews):
        raise AuditUnavailable("Registry proposal evidence is unavailable.")
    result = {}
    for event in events:
        metadata = _verify_event(practice_id, event, int(event["sequence"]))
        row = by_event[event["name"]]
        if (metadata.get("action") != "open_own_record"
                or metadata.get("subjects") != [row.name, row.patient, row.subject_party]
                or metadata.get("actor_id") != row.proposer_roster or metadata.get("role") != row.proposer_role
                or "office_id" not in metadata or metadata["office_id"] not in (None, row.office)):
            raise AuditUnavailable("Registry review authority failed verification.")
        result[row.name] = metadata
    return result


def own_review_offices(practice_id, reviews):
    return {name: event["office_id"] for name, event in _own_proposals(practice_id, reviews).items()}


def read_own_proposal(review):
    event = _own_proposals(review.practice, [review])[review.name]
    after = event["values"].get("after")
    if not after:
        raise AuditUnavailable("Registry proposal values are unavailable.")
    return _decrypt_value(review.practice, after), event["office_id"]


def read_event_after(practice_id, event_id, *, action, subjects):
    """Read an authenticated payload for a previously scoped internal command."""
    row = frappe.db.get_value(
        _EVENT, {"name": event_id, "practice": practice_id},
        ["name", "sequence", "event_mac", "metadata"], as_dict=True, for_update=True,
    )
    if not row:
        raise AuditUnavailable("Registry audit event is unavailable.")
    metadata = _verify_event(practice_id, row, int(row["sequence"]))
    after = metadata["values"].get("after")
    if metadata["action"] != action or metadata["subjects"] != subjects or not after:
        raise AuditUnavailable("Registry audit event does not match the requested command.")
    return _decrypt_value(practice_id, after)


def _read_chain(practice_id, checkpoint):
    sequence, previous_digest = checkpoint
    if sequence:
        rows = _event_rows(practice_id, sequence=sequence)
        if len(rows) != 1 or rows[0]["event_mac"] != previous_digest:
            raise AuditUnavailable("Registry audit trail differs from the independent anchor.")
        _verify_event(practice_id, rows[0], sequence)
    events = []
    for row in _event_rows(practice_id, after=sequence):
        sequence += 1
        events.append(_verify_event(practice_id, row, sequence, previous=previous_digest))
        previous_digest = row["event_mac"]
    return (sequence, previous_digest), events


def _require_patient_absent(patient_id):
    if frappe.db.get_value("Registry Patient Role", patient_id, "name", for_update=True):
        raise AuditUnavailable("The patient role still exists.")


def _require_party_absent(party_id):
    if party_id and frappe.db.get_value("Registry Party", party_id, "name", for_update=True):
        raise AuditUnavailable("The removed party still exists.")


def _removal_scope(event):
    subjects = event["subjects"]
    if (event["values"] or len(subjects) != 1 or not subjects[0]
            or event["reason_code"] != _REMOVAL_REASON):
        raise AuditUnavailable("Registry audit removal scope is invalid.")
    return subjects[0]


def _verify_redaction(event, patient, values):
    scopes = {patient}
    if event.get("removed_party"):
        scopes.add(event["removed_party"])
    targets = []
    for redacted in event["redactions"]:
        value_id = redacted["value_id"]
        original = values.pop(value_id, None)
        if not original or original["ref"].get("owner") not in scopes or redacted != {
            "event_id": original["event_id"], "label": original["label"], "value_id": value_id,
            "commitment": original["ref"]["commitment"],
        }:
            raise AuditUnavailable("Registry audit redaction does not match its original value commitment.")
        targets.append(value_id)
    if any(target["ref"].get("owner") in scopes for target in values.values()):
        raise AuditUnavailable("Registry audit redaction leaves patient-owned values.")
    for value_id in targets:
        if any(frappe.db.get_value(doctype, value_id, "name", for_update=True) for doctype in (_VALUE, _KEY)):
            raise AuditUnavailable("A redacted audit value or key still exists.")


def _verify_contents(practice, events):
    values = {}
    seen_values = set()
    unclassified_subjects = set()
    tombstoned = set()
    pending = None
    try:
        for event in events:
            action = event["action"]
            if pending is not None or action == _TOMBSTONE:
                patient = _removal_scope(event)
                bound_fields = ("subjects", "actor_id", "role", "office_id", "request_id")
                if (action != _TOMBSTONE or pending is None or event["redaction_id"] != pending["event_id"]
                        or any(event[field] != pending[field] for field in bound_fields)
                        or event["backup_copies"] != _BACKUP_BOUNDARY):
                    raise AuditUnavailable("Registry audit redaction is missing its matching tombstone.")
                _require_patient_absent(patient)
                _require_party_absent(pending.get("removed_party"))
                if any(frappe.db.get_value(doctype, name, "name", for_update=True)
                       for doctype, name in event.get("removed_rows", ())):
                    raise AuditUnavailable("A removed registry record has reappeared.")
                tombstoned.add(patient)
                if pending.get("removed_party"):
                    tombstoned.add(pending["removed_party"])
                pending = None
            elif action == _REDACTION:
                patient = _removal_scope(event)
                scopes = {patient} | ({event["removed_party"]} if event.get("removed_party") else set())
                if not scopes.isdisjoint(unclassified_subjects | tombstoned):
                    raise AuditUnavailable("Registry audit redaction has ambiguous or repeated ownership.")
                _verify_redaction(event, patient, values)
                pending = event
            else:
                for label, ref in event["values"].items():
                    value_id = ref["value_id"]
                    owner = ref.get("owner")
                    subjects = set(event["subjects"])
                    if not owner and action == "register_patient" and len(subjects) == 1:
                        # The original single-subject registration stored only its role response.
                        owner = event["subjects"][0]
                        ref = {**ref, "owner": owner}
                    if value_id in seen_values or owner in tombstoned or (owner and owner not in subjects):
                        raise AuditUnavailable("Registry audit value ownership is inconsistent.")
                    if not owner:
                        if not tombstoned.isdisjoint(subjects):
                            raise AuditUnavailable("An unscoped value was added to a removed patient role.")
                        unclassified_subjects.update(subjects)
                    seen_values.add(value_id)
                    values[value_id] = {"event_id": event["event_id"], "label": label,
                                        "ref": ref, "subjects": subjects}
    except (AttributeError, KeyError, TypeError, ValueError):
        raise AuditUnavailable("Registry audit removal evidence is invalid.") from None
    if pending is not None:
        raise AuditUnavailable("Registry audit redaction is missing its matching tombstone.")
    for target in values.values():
        _decrypt_value(practice, target["ref"])
    return values


def _verify_tail(practice_id, checkpoint):
    latest, events = _read_chain(practice_id, checkpoint)
    if checkpoint != _GENESIS and any(event.get("action") in _REMOVAL_ACTIONS for event in events):
        # A new removal can refer to values whose original commitments are already anchored.
        _, events = _read_chain(practice_id, _GENESIS)
    _verify_contents(practice_id, events)
    return latest, events


def _removal_frames(events, *, after=0):
    frames = {}
    for index, event in enumerate(events):
        if event["action"] == _TOMBSTONE and event["sequence"] > after and "removed_rows" in event:
            frames[event["event_id"]] = {"tombstone": event, "events": [events[index - 1], event]}
    return frames


def _protection_frames(events, *, after=0):
    frames = {}
    try:
        for event in events:
            if event["sequence"] > after and "protection" in event:
                from .protective_effects import validate_event

                validate_event(event)
                frames[event["event_id"]] = event
        return frames
    except (AttributeError, KeyError, TypeError, ValueError):
        raise AuditUnavailable("Registry recovery protection evidence is invalid.") from None


def _independent_frames(stream, practice):
    stream.seek(0)
    result = {"removals": {}, "protections": {}}
    try:
        for line in stream:
            fields = _verified_checkpoint(line, practice)
            for kind, collected in result.items():
                frames = fields.get(kind, {})
                if not isinstance(frames, dict) or not collected.keys().isdisjoint(frames):
                    raise ValueError
                collected.update(frames)
        return result
    except (KeyError, TypeError, ValueError):
        raise AuditUnavailable("Registry restore evidence failed verification.") from None


def removal_record(practice, tombstone_id):
    """Read the independently published, PHI-free restore record."""
    try:
        with _open_anchor(_anchor_path(practice)) as stream:
            records = _independent_frames(stream, practice)["removals"]
            if tombstone_id not in records:
                raise AuditUnavailable("Registry restore record is unavailable.")
            return records[tombstone_id]
    except OSError:
        raise AuditUnavailable("Registry restore record is unavailable.") from None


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
            latest, events = _verify_tail(practice_id, checkpoint)
            removals = _removal_frames(events, after=checkpoint[0])
            protections = _protection_frames(events, after=checkpoint[0])
            try:
                frappe.db.commit()
            except Exception:
                raise AuditOutcomeIndeterminate("Registry audit confirmation is pending.") from None
            committed = True
            if latest != checkpoint:
                _append_checkpoint(stream, practice_id, latest, removals=removals, protections=protections)
    except OSError:
        if committed:
            raise AuditOutcomeIndeterminate("Registry audit confirmation is pending.") from None
        raise AuditUnavailable("Registry audit anchor is unavailable.") from None


def verify_practice(practice_id):
    """Verify the complete published trail and return its sequence."""
    return verified_checkpoint(practice_id)[0]


def verified_checkpoint(practice_id):
    """Verify the complete trail and return its independently published coordinate."""
    _lock_practice(practice_id)
    try:
        with _open_anchor(_anchor_path(practice_id)) as stream:
            checkpoint = _read_checkpoint(stream, practice_id)
            latest, events = _verify_tail(practice_id, _GENESIS)
            if latest != checkpoint:
                raise AuditUnavailable("Registry audit trail differs from the independent anchor.")
            frames = {"removals": _removal_frames(events), "protections": _protection_frames(events)}
            if _independent_frames(stream, practice_id) != frames:
                raise AuditUnavailable("Registry restore evidence does not match the audit trail.")
            return latest
    except OSError:
        raise AuditUnavailable("Registry audit anchor is unavailable.") from None
