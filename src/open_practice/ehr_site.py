"""Clinical facts in the practice site's own transaction. No claim writes on receipt."""

import json
import time
from datetime import datetime
from uuid import UUID

import frappe

from .clinical_facts import Receiver
from .ehr_admission import binding, check, locked
from .ehr_history import fingerprint
from .ehr_store import SiteLedger
from .ehr_transport import (
    channel,
    config,
    decode_wire,
    exchange,
    link_for,
    require,
    response,
)
from .ehr_wire import RETRACT, identity
from .ehr_wire import facts as pointers


@frappe.whitelist(methods=["POST"])
def receive(uid, version, wire):
    cfg = config("practice")
    require(cfg, integration=True)
    gate = locked(cfg)
    peer = channel(cfg, uid, version)
    packet = decode_wire(wire)
    message = peer.unpack("notify", packet)
    gate.admit(peer, message)
    gate.observe(message)
    result = Receiver(peer, SiteLedger()).receive(packet)
    if message["message_type"] == RETRACT:
        _record_review(peer, message)
    # Recheck inside the transaction. Expiry loses even to a replay in flight.
    gate.admit(peer, message)
    return response(result)


@frappe.whitelist(methods=["POST"])
def confirm_receipt(uid, version, wire):
    """Proof of an existing receipt only. Never deliver or reapply a message."""
    cfg = config("practice")
    require(cfg, integration=True)
    gate = locked(cfg)
    check(version == "1.0" and gate.phase == "drain", "receipt_unavailable")
    peer = channel(cfg, uid, version)
    query = peer.unpack("receipt.lookup", decode_wire(wire))
    mid = str(UUID(query["event"]))
    entry = gate.record["entries"].get(mid)
    check(
        entry
        and mid not in gate.record["closed"]
        and entry["scope"] == peer.scope
        and query == {"event": mid, "entry": entry, "revision": fingerprint(gate.record)},
        "receipt_mismatch",
    )
    rows = frappe.db.sql(
        "SELECT content,outcome,accepted FROM ehr_receipts WHERE issuer=%s AND event=%s FOR UPDATE",
        (fingerprint([cfg["tenant"], cfg["chart"]]), mid),
    )
    check(
        rows
        and rows[0][0] == entry["digest"]
        and datetime.fromisoformat(rows[0][2]).timestamp() < entry["until"],
        "receipt_unavailable",
    )
    gate.current()
    return response(peer.pack("receipt.confirm/" + mid, {"query": query, "ack": json.loads(rows[0][1])}))


def _record_review(peer, message):
    # Site reads and deliveries serialize on the peer control row.
    payload = message["payload"]
    for target in payload["resource_refs"] + payload.get("supersedes", []):
        ref = fingerprint(identity(target))
        frappe.db.sql(
            """INSERT IGNORE INTO ehr_withdrawal_review(scope,ref,event,content)
            SELECT scope,ref,%s,%s FROM ehr_unresolved_withdrawals WHERE scope=%s AND ref=%s""",
            (str(UUID(message["message_id"])), binding(peer, message), peer.scope, ref),
        )


def resolve_unseen(uid, event, target, evidence):
    """Local billing operator records an external review UUID. Retain the pointer hold."""
    cfg = config("practice")
    require(cfg)
    gate = locked(cfg)
    scope = channel(cfg, uid, gate.version()).scope
    ref, mid = fingerprint(identity(target)), str(UUID(event))
    evidence = UUID(evidence)
    check(evidence.int and str(evidence) != mid, "evidence_required")
    row = frappe.db.sql(
        """SELECT r.content FROM ehr_withdrawal_review r JOIN ehr_receipts a
        ON a.event=r.event AND a.content=r.content WHERE a.issuer=%s
        AND r.scope=%s AND r.ref=%s AND r.event=%s AND r.resolved IS NULL FOR UPDATE""",
        (fingerprint([cfg["tenant"], cfg["chart"]]), scope, ref, mid),
    )
    check(
        row
        and not frappe.db.sql(
            "SELECT 1 FROM ehr_evidence WHERE scope=%s AND ref=%s FOR UPDATE", (scope, ref)
        ),
        "review_required",
    )
    frappe.db.sql("DELETE FROM ehr_unresolved_withdrawals WHERE scope=%s AND ref=%s", (scope, ref))
    check(frappe.db._cursor.rowcount == 1, "unknown_withdrawal")
    frappe.db.sql(
        """UPDATE ehr_withdrawal_review SET actor=%s,evidence=%s,resolved=%s WHERE scope=%s AND ref=%s""",
        (fingerprint(frappe.session.user), str(evidence), int(time.time()), scope, ref),
    )
    gate.current()


def read_facts(encounter):
    cfg = config("practice")
    require(cfg)
    uid = link_for(cfg, encounter)
    gate = locked(cfg)
    peer = channel(cfg, uid, gate.version())

    def transport(packet):
        nonce = peer.unpack("read", packet)["nonce"]
        result = exchange(cfg, uid, peer.version, packet)
        message = peer.unpack("response/" + nonce, result)
        peer.validate(message)
        gate.observe(message)
        if message["payload"].get("result") == "facts":
            for ref in pointers(message["payload"], encounter):
                check(
                    not frappe.db.sql(
                        "SELECT 1 FROM ehr_withdrawal_review WHERE scope=%s AND ref=%s FOR UPDATE",
                        (peer.scope, fingerprint(identity(ref))),
                    ),
                    "withdrawn_fact",
                )
        return result

    facts = Receiver(peer, SiteLedger()).read(transport, encounter)
    gate.current()
    check(facts is not None, "no_billable_facts")
    return facts


@frappe.whitelist(methods=["POST"])
def review(encounter):
    require(config("practice"))
    from .billing import billing_facts

    facts = billing_facts(encounter)
    return {"revision": facts.revision, "diagnosis_count": len(facts.diagnoses)}


@frappe.whitelist(methods=["POST"])
def review_status(encounter, revision):
    cfg = config("practice")
    require(cfg)
    gate = locked(cfg)
    peer = channel(cfg, link_for(cfg, encounter), gate.version())
    # A billing operator may inspect an existing hold on an ended link.
    reader = Receiver(peer, SiteLedger(), authorize_review=lambda scope: scope == peer.scope)
    check(
        frappe.db.sql(
            """SELECT 1 FROM ehr_evidence e JOIN ehr_fact_history h ON h.scope=e.scope AND h.ref=e.ref
        WHERE e.scope=%s AND e.revision=%s AND h.encounter=%s LIMIT 1 FOR UPDATE""",
            (peer.scope, revision, fingerprint(encounter)),
        ),
        "unknown_revision",
    )
    submitted = _transmitted(encounter, revision)
    result = reader.review_action(revision, submitted=submitted)
    gate.current()
    return result


def _transmitted(encounter, revision):
    cases = frappe.db.sql(
        """SELECT name FROM `tabOpenPractice Billing Case` WHERE chart_encounter_ref=%s
        AND chart_revision=%s AND docstatus!=2 ORDER BY name FOR UPDATE""",
        (encounter, revision),
    )
    sent = False
    for (name,) in cases:
        case = frappe.get_doc("OpenPractice Billing Case", name, for_update=True)
        case.check_permission("read")
        check(case.chart_encounter_ref == encounter and case.chart_revision == revision)
        if case.docstatus != 1 or not case.claim_batch:
            continue
        batch = frappe.get_doc("OpenPractice Claim Batch", case.claim_batch, for_update=True)
        batch.check_permission("read")
        check(any(item.billing_case == name for item in batch.billing_cases), "invalid_batch")
        if batch.docstatus == 1 and batch.portal_reference:
            check(batch.file_sha256 and batch.upload_file_sha256 == batch.file_sha256, "invalid_batch")
            sent = True
    return sent
