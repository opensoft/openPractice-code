"""Synthetic QA workspace protocol for a dedicated, already admitted 2.0 peer pair."""

import json
import time
from hmac import compare_digest, digest
from uuid import UUID

import frappe
from frappe.utils.password import decrypt, encrypt

from .ehr_admission import check, locked, pair_id
from .ehr_wire import encode

VERSION = "2.0"
SUBSCRIBER = "BILLING-TEST-000001"


def validate_slot(cfg):
    check(cfg.get("workspace_mode") == "synthetic-qa" and cfg["tenant"].startswith("SYN-")
          and cfg.get("links") == {}, "workspace_disabled")


def workspace(cfg, *, lock=False):
    validate_slot(cfg)
    if lock:
        gate = locked(cfg)
        gate.current()
        check(gate.phase == "retired" and gate.version() == VERSION, "workspace_disabled")
    rows = frappe.db.sql(
        "SELECT practice_ref,workspace_id,sample FROM ehr_workspace WHERE pair=%s"
        + (" FOR UPDATE" if lock else ""), (pair_id(cfg),), as_dict=True,
    )
    return rows[0] if rows else None


def create(cfg, ref, workspace_id, actor):
    frappe.db.sql(
        """INSERT INTO ehr_workspace(pair,practice_ref,workspace_id,started_by,started_at)
           VALUES(%s,%s,%s,%s,%s)""", (pair_id(cfg), ref, workspace_id, actor, int(time.time())),
    )


def save_sample(cfg, row, sample):
    check(set(sample) == {"patient", "uid", "encounter"})
    check(str(UUID(sample["uid"])) == sample["uid"] and sample["patient"])
    check(sample["encounter"] == "SYN-" + row.workspace_id)
    if row.sample:
        check(json.loads(decrypt(row.sample)) == sample, "workspace_conflict")
        return
    frappe.db.sql(
        "UPDATE ehr_workspace SET sample=%s WHERE pair=%s AND workspace_id=%s AND sample IS NULL",
        (encrypt(encode(sample).decode()), pair_id(cfg), row.workspace_id),
    )


def with_workspace(cfg):
    row = workspace(cfg)
    if not row or not row.sample:
        return cfg
    sample = json.loads(decrypt(row.sample))
    link = dict(patient=sample["patient"], subscriber=SUBSCRIBER,
                encounters=[sample["encounter"]], billing_access="active", historical_withdrawals=True)
    return dict(cfg, links={sample["uid"]: link})


def seal(cfg, direction, message):
    key = bytes.fromhex(cfg["link_key"])
    check(len(key) >= 32 and key != bytes.fromhex(cfg["transport_key"]))
    body = encode(message)
    prefix = encode(["synthetic-workspace-v1", pair_id(cfg), direction])
    return digest(key, prefix + b"\n" + body, "sha256") + body


def unpack(cfg, direction, packet):
    check(32 < len(packet) <= 4096, "schema_invalid")
    message = json.loads(packet[32:])
    check(isinstance(message, dict) and compare_digest(packet, seal(cfg, direction, message)),
          "schema_invalid")
    return message
