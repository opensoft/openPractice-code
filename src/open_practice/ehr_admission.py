"""Bilateral admission for one ordered site pair. No signing keys or activation endpoint."""

import base64
import json
import re
import time
from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from uuid import UUID

from .ehr_history import fingerprint
from .ehr_wire import CONTRACT, PINS, RETRACT, Refused, encode, validator

MAX_LEGACY = 1000


def check(ok, code="admission_refused"):
    if not ok:
        raise Refused(code)


def binding(peer, message):
    # Compare only the receiver's sanitized representation. Unknown causes
    # and omitted causes have exactly the effect of a neutral withdrawal.
    value = deepcopy(message)
    value["message_id"] = str(UUID(value["message_id"]))
    if value["message_type"] == RETRACT:
        if value["payload"].get("retraction_reason") != "entered_in_error":
            value["payload"]["retraction_reason"] = "withdrawn"
    return fingerprint([peer.scope, value])


def pair_id(cfg):
    return fingerprint([cfg["tenant"], cfg["chart"], cfg["practice"], CONTRACT, PINS])


def _signatures(cfg, proof, payload):
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

    keys = [base64.b64decode(cfg["approvers"][role], validate=True) for role in ("chart", "practice")]
    check(keys[0] != keys[1] and all(k != bytes.fromhex(cfg["transport_key"]) for k in keys))
    for role, key in zip(("chart", "practice"), keys, strict=True):
        try:
            signature = base64.b64decode(proof[role], validate=True)
            Ed25519PublicKey.from_public_bytes(key).verify(signature, payload)
        except (KeyError, TypeError, ValueError, InvalidSignature):
            raise Refused("approval_invalid") from None


def retirement_proof(cfg, ledger, event, content, accepted, signatures):
    """Both custodians attest final acceptance and closure of retry and redrive."""
    check(isinstance(content, str) and re.fullmatch("[a-f0-9]{64}", content), "invalid_receipt")
    try:
        stamp = datetime.fromisoformat(accepted)
    except (TypeError, ValueError):
        raise Refused("invalid_receipt") from None
    check(stamp.tzinfo == timezone.utc and stamp.isoformat() == accepted, "invalid_receipt")
    check(isinstance(signatures, dict) and set(signatures) == {"chart", "practice"}, "approval_invalid")
    check(all(isinstance(s, str) and len(s) == 88 for s in signatures.values()), "approval_invalid")
    record = dict(pair=pair_id(cfg), ledger=ledger, event=event, content=content, accepted=accepted,
                  disposition="accepted_retry_and_redrive_closed")
    _signatures(cfg, signatures, b"ehr-withdrawal-retirement-v1\0" + encode(record))
    return dict(record=record, **signatures)


def verify(cfg, proof):
    record = proof.get("record") if isinstance(proof, dict) else None
    check(isinstance(record, dict) and record.get("pins") == PINS, "schema_invalid")
    check(record["pair"] == pair_id(cfg) and record["contract"] == CONTRACT)
    check(record["legacy_reconciled"] is True and type(record["sequence"]) is int)
    _signatures(cfg, proof, b"ehr-admission-v1\0" + encode(record))
    entries = record["entries"]
    check(isinstance(entries, dict) and len(entries) <= MAX_LEGACY)
    for event, entry in entries.items():
        check(str(UUID(event)) == event and set(entry) == {"scope", "digest", "until"})
        check(
            type(entry["until"]) is int
            and all(len(bytes.fromhex(entry[k])) == 32 for k in ("scope", "digest"))
        )
    return record


def transition(previous, record):
    old = previous["phase"] if previous else None
    phase = record["phase"]
    check(record["previous"] == (fingerprint(previous) if previous else None))
    check(record["sequence"] == (previous["sequence"] + 1 if previous else 1))
    check(
        (old, phase)
        in {
            (None, "legacy"),
            ("legacy", "frozen"),
            ("frozen", "drain"),
            ("drain", "drain"),
            ("drain", "retired"),
        }
    )
    entries, closed = record["entries"], record["closed"]
    check(isinstance(closed, dict) and set(closed) <= set(entries))
    if phase == "legacy":
        check(not entries)
    if phase == "frozen":
        check(not closed and all(row["until"] > time.time() for row in entries.values()))
    if old in ("frozen", "drain"):
        check(previous["entries"] == entries and previous["closed"].items() <= closed.items())
    if old == "frozen":
        check(not closed)
    check(all(s in ("accepted", "expired") for s in closed.values()))
    recovered = record.get("recovered", {})
    check(isinstance(recovered, dict) and set(recovered) <= set(closed))
    if previous:
        check(previous.get("recovered", {}).items() <= recovered.items())
    for event, accepted in recovered.items():
        check(closed[event] == "accepted" and isinstance(accepted, str))
        stamp = datetime.fromisoformat(accepted)
        check(stamp.tzinfo is not None and stamp.timestamp() < entries[event]["until"], "receipt_mismatch")
    for event, status in closed.items():
        if status == "expired":
            check(entries[event]["until"] <= time.time(), "still_eligible")
    if phase == "retired":
        check(closed.keys() == entries.keys())


def witness(cfg):
    # Provisioned independently of either database by the approval authority.
    # A restored database cannot make its own old record current.
    path = Path(cfg["current_record"])
    check(path.is_absolute())
    return verify(cfg, json.loads(path.read_bytes()))


@dataclass
class Gate:
    cfg: dict
    record: dict

    @property
    def phase(self):
        return self.record["phase"]

    def current(self):
        check(witness(self.cfg) == self.record, "stale_checkpoint")

    def version(self, *, creating=False):
        check(creating or self.phase != "frozen", "reads_paused")
        return "1.0" if self.phase == "legacy" else "2.0"

    def admit(self, peer, message):
        self.current()
        peer.validate(message)
        if self.phase == "legacy":
            check(peer.version == "1.0", "schema_invalid")
        elif peer.version == "1.0":
            event = str(UUID(message["message_id"]))
            row = self.record["entries"].get(event)
            check(
                self.phase == "drain"
                and row
                and event not in self.record["closed"]
                and row["until"] > time.time()
                and row["scope"] == peer.scope
                and row["digest"] == binding(peer, message),
                "schema_invalid",
            )
        else:
            check(self.phase in ("drain", "retired"), "schema_invalid")

    def observe(self, message):
        # Track incompatibilities even on subsequently ended links. Never
        # reconstruct a legacy identity from a hash, round it, or edit it.
        probe = dict(message, contract_version="2.0")
        if message["contract_version"] == "1.0" and message["message_type"] == RETRACT:
            # The legacy envelope was validated by admit(). Probe every identity,
            # including extra pointers, without imposing 2.0 target placement.
            payload = message["payload"]
            probe["payload"] = {"resource_refs": payload["resource_refs"] + payload.get("supersedes", [])}
        if not validator("2.0").is_valid(probe):
            check(self.phase == "legacy", "legacy_incompatible")
            import frappe

            frappe.db.sql("UPDATE ehr_control SET incompatible=1 WHERE pair=%s", (self.record["pair"],))


def _control(cfg):
    import frappe

    pair = pair_id(cfg)
    rows = frappe.db.sql(
        "SELECT revision,record_json,incompatible FROM ehr_control WHERE pair=%s FOR UPDATE", (pair,)
    )
    if not rows:
        return None, False
    rev, data, incompatible = rows[0]
    active = json.loads(data)
    check(rev == fingerprint(active), "stale_checkpoint")
    staged = _candidate(pair)
    current = witness(cfg)
    if staged:
        revision, raw = staged
        proof = json.loads(raw)
        # Publication is irrevocable. A published freeze can be observed after
        # its deadline, so do not revalidate the original staging time here.
        check(
            verify(cfg, proof) == current and revision == fingerprint(current) and current["previous"] == rev,
            "stale_checkpoint",
        )
        _commit(proof, current)
        frappe.db.sql("DELETE FROM ehr_staged WHERE pair=%s", (pair,))
    else:
        check(current == active, "stale_checkpoint")
    return current, incompatible


def _candidate(pair):
    import frappe

    rows = frappe.db.sql("SELECT revision,proof FROM ehr_staged WHERE pair=%s FOR UPDATE", (pair,))
    return rows[0] if rows else None


def locked(cfg):
    record, _ = _control(cfg)
    check(record is not None, "not_installed")
    return Gate(cfg, record)


def abort_stage(proof):
    """Local custodian only, while publication is suspended on both peers."""
    import frappe

    cfg = frappe.conf["ehr_exchange"]
    record = verify(cfg, proof)
    pair = record["pair"]
    rows = frappe.db.sql("SELECT revision,record_json FROM ehr_control WHERE pair=%s FOR UPDATE", (pair,))
    candidate = _candidate(pair)
    rev = fingerprint(record)
    check(rows and candidate and candidate[0] == rev, "wrong_candidate")
    current = witness(cfg)
    check(
        rows[0][0] == fingerprint(current) == record["previous"] and json.loads(rows[0][1]) == current,
        "stale_checkpoint",
    )
    frappe.db.sql(
        "INSERT INTO ehr_aborts VALUES(%s,%s,%s,%s)",
        (rev, record["previous"], int(time.time()), fingerprint(frappe.session.user)),
    )
    frappe.db.sql("DELETE FROM ehr_staged WHERE pair=%s AND revision=%s", (pair, rev))
    check(witness(cfg) == current, "stale_checkpoint")


def pending(pair):
    import frappe

    rows = frappe.db.sql(
        """SELECT message_id,scope,binding FROM ehr_outbox
        WHERE pair=%s AND wire_version='1.0' AND status NOT IN ('accepted','expired') FOR UPDATE""",
        (pair,),
    )
    return {event: (scope, digest) for event, scope, digest in rows}


def install(proof):
    """Local administrative operation. Stage before publishing the external current record."""
    import frappe

    cfg = frappe.conf["ehr_exchange"]
    record = verify(cfg, proof)
    pair = record["pair"]
    # Idempotent staging before the external witness advances.
    rows = frappe.db.sql("SELECT revision FROM ehr_control WHERE pair=%s FOR UPDATE", (pair,))
    candidate = _candidate(pair)
    if rows and candidate and candidate[0] == fingerprint(record) and witness(cfg) != record:
        check(rows[0][0] == record["previous"] == fingerprint(witness(cfg)), "stale_checkpoint")
        return
    previous, incompatible = _control(cfg)
    if previous == record:
        return
    transition(previous, record)
    if previous:
        check(witness(cfg) == previous, "stale_checkpoint")
        check(not incompatible, "legacy_incompatible")
        check(cfg["role"] in ("chart", "practice") and cfg["local_site"] == frappe.local.site)
    else:
        check(witness(cfg) == record, "stale_checkpoint")
        for table in ("control", "audit", "fact_history", "outbox", "receipts", "deliveries"):
            check(
                not frappe.db.sql(f"SELECT 1 FROM ehr_{table} LIMIT 1 FOR UPDATE"),
                "reconciliation_required",
            )
    if record["phase"] != "legacy":
        for table in ("pending", "provisional", "unresolved_withdrawals"):
            check(
                not frappe.db.sql(f"SELECT 1 FROM ehr_{table} LIMIT 1 FOR UPDATE"),
                "reconciliation_required",
            )
        entries = record["entries"]
        expected = {k: (v["scope"], v["digest"]) for k, v in entries.items()}
        if cfg["role"] == "chart":
            if record["phase"] == "frozen":
                check(pending(pair) == expected, "inventory_changed")
            for event, status in record["closed"].items():
                row = frappe.db.sql(
                    """SELECT status,scope,binding,attempts FROM ehr_outbox
                    WHERE pair=%s AND message_id=%s AND wire_version='1.0' FOR UPDATE""",
                    (pair, event),
                )
                check(row and tuple(row[0][1:3]) == expected[event], "inventory_changed")
                prior = row[0][0]
                if status == "accepted":
                    check(
                        prior == "accepted"
                        or (prior != "expired" and row[0][3] > 0 and event in record.get("recovered", {})),
                        "missing_receipt",
                    )
                else:
                    check(prior != "accepted", "receipt_mismatch")
            if record["phase"] == "retired":
                check(set(pending(pair)) <= set(record["closed"]))
        else:
            issuer = fingerprint([cfg["tenant"], cfg["chart"]])
            for event, (_, content) in expected.items():
                receipt = frappe.db.sql(
                    "SELECT content,accepted FROM ehr_receipts WHERE issuer=%s AND event=%s FOR UPDATE",
                    (issuer, event),
                )
                status = record["closed"].get(event)
                check(not receipt or receipt[0][0] == content and status != "expired")
                check(status != "accepted" or receipt, "missing_receipt")
                if event in record.get("recovered", {}):
                    check(receipt and receipt[0][1] == record["recovered"][event], "receipt_mismatch")
            # Freeze inventories all pending 1.0 work. After publication only
            # listed 1.0 events can be admitted, so new IDs belong to 2.0.
            for event, digest in frappe.db.sql(
                "SELECT event,content FROM ehr_pending_deliveries WHERE issuer=%s FOR UPDATE", (issuer,)
            ):
                if record["phase"] != "frozen" and event not in expected:
                    continue
                check(
                    event in expected
                    and expected[event][1] == digest
                    and record["closed"].get(event) != "accepted",
                    "inventory_changed",
                )
    if previous:
        rev = fingerprint(record)
        check(not frappe.db.sql("SELECT 1 FROM ehr_aborts WHERE revision=%s", (rev,)), "aborted_candidate")
        frappe.db.sql("INSERT INTO ehr_staged VALUES(%s,%s,%s)", (pair, rev, encode(proof).decode()))
    else:
        _commit(proof, record)


def _commit(proof, record):
    import frappe

    pair = record["pair"]
    rev = fingerprint(record)
    frappe.db.sql(
        """INSERT INTO ehr_control(pair,revision,record_json) VALUES(%s,%s,%s)
        ON DUPLICATE KEY UPDATE revision=VALUES(revision),record_json=VALUES(record_json)""",
        (pair, rev, encode(record).decode()),
    )
    frappe.db.sql(
        "INSERT INTO ehr_audit VALUES(%s,%s,%s,%s,%s)",
        (rev, pair, record["phase"], int(time.time()), encode(proof).decode()),
    )
    issuer = fingerprint([frappe.conf["ehr_exchange"]["tenant"], frappe.conf["ehr_exchange"]["chart"]])
    for event, status in record["closed"].items():
        if status == "expired":
            # The signed disposition closes transport only. Keep pending
            # lineage and retired evidence until a verified read resolves it.
            content = record["entries"][event]["digest"]
            frappe.db.sql(
                """INSERT IGNORE INTO ehr_expired_corrections
                SELECT issuer,event,content,%s FROM ehr_pending_deliveries
                WHERE issuer=%s AND event=%s AND content=%s""",
                (rev, issuer, event, content),
            )
            frappe.db.sql(
                "DELETE FROM ehr_pending_deliveries WHERE issuer=%s AND event=%s AND content=%s",
                (issuer, event, content),
            )
            frappe.db.sql(
                """UPDATE ehr_outbox SET status='expired',lease=NULL,envelope=NULL
                WHERE message_id=%s AND pair=%s AND status!='accepted'""",
                (event, pair),
            )
        elif event in record.get("recovered", {}):
            accepted = int(datetime.fromisoformat(record["recovered"][event]).timestamp())
            frappe.db.sql(
                """UPDATE ehr_outbox SET status='accepted',lease=NULL,envelope=NULL,
                last_code='reconciled',accepted=%s WHERE message_id=%s AND pair=%s
                AND wire_version='1.0' AND status!='accepted'""",
                (accepted, event, pair),
            )
