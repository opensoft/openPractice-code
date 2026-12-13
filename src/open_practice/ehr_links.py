"""Patient-link 1.0 revocation and receipt for provisioned links.

Clinical-facts version changes never select or retire this independent contract.
"""

import json
import time
from datetime import datetime, timezone
from functools import lru_cache
from hmac import compare_digest, digest
from uuid import UUID, uuid4

import frappe
from frappe.utils.password import decrypt, encrypt
from jsonschema import Draft202012Validator, FormatChecker

from .ehr_admission import check, pair_id
from .ehr_history import fingerprint
from .ehr_transport import channel, config, decode_wire, exchange, require, require_link_version, response
from .ehr_wire import Refused, encode, pinned_schema

NAME = "openpractice-ehr-patient-link"
PIN = "82d87592de7101a5aa0ac4a4c926a4c5ebced906f48508ca4961685905f600a3"
ROLE = "chart" if __package__ == "open_chart" else "practice"
OTHER = "practice" if ROLE == "chart" else "chart"


@lru_cache(maxsize=1)
def schema():
    document = pinned_schema(NAME + "-1.0.schema.json", PIN)
    return Draft202012Validator(document, format_checker=FormatChecker())


def _tag(cfg, uid, body):
    check(cfg.get("patient_link_pin") == PIN, "schema_invalid")
    key = bytes.fromhex(cfg["link_key"])
    check(len(key) >= 32 and key != bytes.fromhex(cfg["transport_key"]))
    meta = [cfg["tenant"], cfg["chart"], cfg["practice"], uid, NAME, "1.0", PIN]
    return digest(key, encode(meta) + b"\n" + body, "sha256").hex().encode()


def _pack(cfg, uid, message):
    check(schema().is_valid(message), "schema_invalid")
    body = encode(message)
    return _tag(cfg, uid, body) + b"\n" + body


def _unpack(cfg, uid, packet, kind):
    check(len(packet) <= 8192, "schema_invalid")
    tag, separator, body = packet.partition(b"\n")
    check(separator and compare_digest(_tag(cfg, uid, body), tag), "schema_invalid")
    # Verify the original bytes first. Require the same canonical representation as the sender.
    validator = schema()
    try:
        msg = json.loads(body)
        valid = encode(msg) == body and validator.is_valid(msg)
    except (ValueError, RecursionError):
        raise Refused("schema_invalid") from None
    check(valid, "schema_invalid")
    check(msg["issuer"] == cfg[OTHER] and msg["subject"] == channel(cfg, uid, "1.0").subject)
    check(msg["link_id"] == uid and msg["message_type"] == kind)
    return msg


def _message(cfg, uid, kind, payload, mid):
    return dict(
        contract=NAME,
        contract_version="1.0",
        issuer=cfg[ROLE],
        link_id=uid,
        message_type=kind,
        message_id=mid,
        payload=payload,
        issued_at=datetime.now(timezone.utc).isoformat(),
        subject=channel(cfg, uid, "1.0").subject,
    )


def _lock(cfg):
    # Serialize with clinical reads without depending on their phase.
    check(frappe.db.sql("SELECT pair FROM ehr_control WHERE pair=%s FOR UPDATE", (pair_id(cfg),)))


def _revoke(cfg, uid):
    frappe.db.sql(
        "INSERT IGNORE INTO ehr_revoked(pair,uid,effective_end) VALUES(%s,%s,%s)",
        (pair_id(cfg), uid, int(time.time())),
    )


@frappe.whitelist(methods=["POST"])
def revoke(uid, event, reason):
    cfg = config(ROLE)
    require(cfg)
    check(frappe.session.user in cfg["link_operators"], "not_authorized")
    _lock(cfg)
    mid = str(UUID(event))
    actor = cfg["operators"][frappe.session.user]
    msg = _message(cfg, uid, "link.revoked", dict(reason=reason, revoked_by=actor), mid)
    _pack(cfg, uid, msg)
    issuer = fingerprint([cfg["tenant"], cfg[ROLE]])
    intent = fingerprint([uid, msg["subject"], msg["payload"]])
    saved = frappe.db.sql(
        "SELECT digest FROM ehr_links WHERE issuer=%s AND event=%s FOR UPDATE", (issuer, mid)
    )
    if saved:
        check(saved[0][0] == intent, "event_conflict")
        return mid
    check(
        not frappe.db.sql(
            "SELECT 1 FROM ehr_revoked WHERE pair=%s AND uid=%s FOR UPDATE", (pair_id(cfg), uid)
        )
    )
    _revoke(cfg, uid)
    frappe.db.sql(
        "INSERT INTO ehr_links VALUES(%s,%s,%s,%s,%s,'queued',0)",
        (issuer, mid, uid, intent, encrypt(encode(msg).decode())),
    )
    return mid


@frappe.whitelist(methods=["POST"])
def receive(uid, version, wire=None):
    cfg = config(ROLE)
    require(cfg, integration=True)
    require_link_version(cfg, uid, version, ("1.0",))
    msg = _unpack(cfg, uid, decode_wire(wire), "link.revoked")
    _lock(cfg)
    issuer = fingerprint([cfg["tenant"], cfg[OTHER]])
    mid = str(UUID(msg["message_id"]))
    saved = frappe.db.sql(
        "SELECT digest,body FROM ehr_links WHERE issuer=%s AND event=%s FOR UPDATE", (issuer, mid)
    )
    if saved:
        check(saved[0][0] == fingerprint(msg), "event_conflict")
        ack = json.loads(decrypt(saved[0][1]))
    else:
        _revoke(cfg, uid)
        ack = _message(cfg, uid, "message.ack", dict(acked_message_id=mid, result="received"), str(uuid4()))
        frappe.db.sql(
            "INSERT INTO ehr_links VALUES(%s,%s,%s,%s,%s,'received',0)",
            (issuer, mid, uid, fingerprint(msg), encrypt(encode(ack).decode())),
        )
    return response(_pack(cfg, uid, ack))


def dispatch():
    if not frappe.conf.get("ehr_exchange"):
        return 0
    cfg = config(ROLE)
    issuer = fingerprint([cfg["tenant"], cfg[ROLE]])
    rows = frappe.db.sql(
        """SELECT event,uid,body FROM ehr_links WHERE issuer=%s AND state='queued'
        AND due<=%s ORDER BY due LIMIT 10 FOR UPDATE""",
        (issuer, int(time.time())),
    )
    for mid, _, _ in rows:
        frappe.db.sql(
            "UPDATE ehr_links SET due=%s WHERE issuer=%s AND event=%s",
            (int(time.time()) + 180, issuer, mid),
        )
    frappe.db.commit()
    sent = 0
    for mid, uid, encrypted in rows:
        try:
            packet = _pack(cfg, uid, json.loads(decrypt(encrypted)))
            reply = exchange(cfg, uid, "1.0", packet, patient_link=True)
            ack = _unpack(cfg, uid, reply, "message.ack")
            check(ack["payload"] == {"acked_message_id": mid, "result": "received"})
        except Exception:
            # Keep this row's original encrypted event and retry lease. Do not
            # log peer responses or stop delivery of unrelated revocations.
            frappe.db.rollback()
            continue
        frappe.db.sql(
            "UPDATE ehr_links SET state='accepted',body=NULL WHERE issuer=%s AND event=%s", (issuer, mid)
        )
        frappe.db.commit()
        sent += 1
    return sent
