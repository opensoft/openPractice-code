"""Clinical facts in the practice site's own transaction. No claim writes on receipt."""

import json
import time
from uuid import UUID

import frappe

from .clinical_facts import Receiver
from .ehr_admission import Gate, binding, check, locked, pair_id, retirement_proof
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
from .ehr_wire import Refused, encode, identity


def _unpack_clinical(peer, route, packet):
    """Translate transport failures to EB-10 reasons only at the site boundary."""
    try:
        return peer.unpack(route, packet)
    except Refused as error:
        if error.args != ("invalid_binding",):
            raise
    raise Refused("schema_invalid")


@frappe.whitelist(methods=["POST"])
def receive(uid, version, wire=None):
    cfg = config("practice")
    require(cfg, integration=True)
    peer = channel(cfg, uid, version)
    packet = decode_wire(wire)
    message = _unpack_clinical(peer, "notify", packet)
    gate = locked(cfg)
    gate.admit(peer, message)
    gate.observe(message)
    mid = str(UUID(message["message_id"]))
    check(
        not frappe.db.sql(
            "SELECT 1 FROM ehr_expired_corrections WHERE issuer=%s AND event=%s FOR UPDATE",
            (fingerprint([peer.tenant, peer.chart]), mid),
        ),
        "event_conflict",
    )
    from .registry.ehr_charge_intake import stage

    result = Receiver(peer, SiteLedger()).receive(packet, on_withdrawal=_record_review, on_final=stage)
    # Re-resolve both the sender and the link before disclosing a replay or
    # committing the first receipt. An earlier channel can close over a stale link.
    current = config("practice")
    require(current, integration=True)
    bound = channel(current, uid, version)
    check(bound.scope == peer.scope and bound.key == peer.key, "not_authorized")
    Gate(current, gate.record).admit(bound, message)
    return response(result)


def retire_withdrawal(event, signatures):
    """Local custodian only. Serialize with admission and delivery in the caller's transaction."""
    cfg = config("practice")
    require(cfg)
    try:
        canonical = str(UUID(event)) if isinstance(event, str) else None
    except ValueError:
        canonical = None
    check(canonical and canonical == event, "invalid_event")
    gate = locked(cfg)
    if event in gate.record["entries"]:
        check(gate.record["closed"].get(event) == "accepted", "retry_open")
    issuer = fingerprint([cfg["tenant"], cfg["chart"]])
    rows = frappe.db.sql(
        "SELECT content,accepted,outcome FROM ehr_receipts WHERE issuer=%s AND event=%s FOR UPDATE",
        (issuer, event),
    )
    check(rows, "missing_receipt")
    content, accepted, outcome = rows[0]
    proof = retirement_proof(cfg, "site", event, content, accepted, signatures)
    action = json.loads(outcome)["action"]
    check(action in ("review_withdrawal", "outcome_retired"), "not_withdrawal")
    if action == "review_withdrawal":
        frappe.db.sql(
            "UPDATE ehr_receipts SET outcome=%s WHERE issuer=%s AND event=%s",
            (encode({"action": "outcome_retired"}).decode(), issuer, event),
        )
        check(frappe.db._cursor.rowcount == 1, "missing_receipt")
        proof["operator"] = fingerprint(frappe.session.user)
        frappe.db.sql(
            "INSERT INTO ehr_audit VALUES(%s,%s,%s,%s,%s)",
            (fingerprint(proof["record"]), pair_id(cfg), "retire_reply", int(time.time()), encode(proof).decode()),
        )
    require(cfg)
    gate.current()


def _record_review(peer, message):
    # Site reads and deliveries serialize on the peer control row.
    payload = message["payload"]
    event = str(UUID(message["message_id"]))
    content = binding(peer, message)
    pointers = payload["resource_refs"] + payload.get("supersedes", [])
    for ref in sorted({fingerprint(identity(target)) for target in pointers}):
        frappe.db.sql(
            """INSERT IGNORE INTO ehr_withdrawal_review(scope,ref,event,content)
            SELECT scope,ref,%s,%s FROM ehr_unresolved_withdrawals WHERE scope=%s AND ref=%s""",
            (event, content, peer.scope, ref),
        )


def _resolution_sequence(scope):
    # Callers hold the peer control lock. Read just the last index entry for this scope.
    rows = frappe.db.sql(
        "SELECT resolution_seq FROM ehr_withdrawal_review WHERE scope=%s "
        "ORDER BY resolution_seq DESC LIMIT 1 FOR UPDATE", (scope,),
    )
    return rows[0][0] if rows else 0


def resolve_unseen(uid, event, target, evidence):
    """Record identifiers-only investigation evidence, never invent a clinical guard."""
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
    check(row, "review_required")
    frappe.db.sql(
        """UPDATE ehr_withdrawal_review SET actor=%s,evidence=%s,resolved=%s,resolution_seq=%s
        WHERE scope=%s AND ref=%s AND event=%s AND resolved IS NULL""",
        (fingerprint(frappe.session.user), str(evidence), int(time.time()),
         _resolution_sequence(scope) + 1, scope, ref, mid),
    )
    if not frappe.db.sql(
        "SELECT 1 FROM ehr_withdrawal_review WHERE scope=%s AND ref=%s AND resolved IS NULL FOR UPDATE",
        (scope, ref),
    ):
        frappe.db.sql("DELETE FROM ehr_unresolved_withdrawals WHERE scope=%s AND ref=%s", (scope, ref))
        check(frappe.db._cursor.rowcount == 1, "unknown_withdrawal")
    gate.current()


def _billing_peer(encounter):
    from .site import _registry_link

    cfg = config("practice")
    require(cfg)
    uid = link_for(cfg, encounter)
    _registry_link(cfg["links"][uid]["subscriber"], ())
    gate = locked(cfg)
    peer = channel(cfg, uid, gate.version())
    return cfg, uid, gate, peer


def _read_projection(encounter, cfg, uid, gate, peer):
    def transport(packet):
        nonce = peer.unpack("read", packet)["nonce"]
        result = exchange(cfg, uid, peer.version, packet)
        message = _unpack_clinical(peer, "response/" + nonce, result)
        peer.validate(message)
        gate.observe(message)
        return result

    facts = Receiver(peer, SiteLedger()).read(transport, encounter)
    gate.current()
    return facts


def _queued_projection(encounter, cfg, uid, gate, peer, resume):
    """Authenticate in two short transactions. Only the isolated queue worker may release its locks."""
    from uuid import uuid4

    peer.require("read")
    nonce = uuid4().hex
    request = peer.pack("read", {"nonce": nonce, "encounter": encounter})
    # An unseen withdrawal remains a review, never a manufactured match. Even if
    # resolved while waiting, do not admit an older response across that decision.
    resolved = _resolution_sequence(peer.scope)
    frappe.db.rollback()
    packet = exchange(cfg, uid, peer.version, request)
    current, renewed = resume()
    check(current.record == gate.record and renewed.scope == peer.scope and renewed.key == peer.key
          and renewed.version == peer.version, "stale_checkpoint")
    renewed.require("read")
    message = _unpack_clinical(renewed, "response/" + nonce, packet)
    renewed.validate(message)
    check(message["message_type"] == "facts.result", "unexpected_response")
    current.observe(message)
    ledger = SiteLedger()
    # No pending nonce is committed across the request. Known withdrawals are
    # checked by the normal history rules. Check unseen exact pointers separately.
    with ledger.transaction() as db:
        facts = Receiver(renewed, ledger)._accept_facts(db, nonce, encounter, message)
        check(facts is not None, "no_billable_facts")
        _check_queued_withdrawals(renewed.scope, facts.revision, resolved)
        current.current()
        return facts


def _check_queued_withdrawals(scope, revision, resolved):
    rows = frappe.db.sql(
        """SELECT w.resolution_seq,w.resolved,u.ref FROM ehr_evidence e
           LEFT JOIN ehr_withdrawal_review w ON w.scope=e.scope AND w.ref=e.ref
           LEFT JOIN ehr_unresolved_withdrawals u ON u.scope=e.scope AND u.ref=e.ref
           WHERE e.scope=%s AND e.revision=%s FOR UPDATE""",
        (scope, revision),
    )
    check(rows and all(not pending and (sequence is None or (at is not None and sequence <= resolved))
                       for sequence, at, pending in rows), "hold_for_review")


def read_facts(encounter):
    facts = _read_projection(encounter, *_billing_peer(encounter))
    check(facts is not None, "no_billable_facts")
    return facts


def _require_evidence(peer, encounter, revision):
    check(
        frappe.db.sql(
            """SELECT 1 FROM ehr_evidence e JOIN ehr_fact_history h ON h.scope=e.scope AND h.ref=e.ref
            WHERE e.scope=%s AND e.revision=%s AND h.encounter=%s LIMIT 1 FOR UPDATE""",
            (peer.scope, revision, fingerprint(encounter)),
        ),
        "unknown_revision",
    )


def require_current(encounter, revision):
    """Check the active link and outstanding withdrawals under the exchange lock."""
    _, _, gate, peer = _billing_peer(encounter)
    _require_evidence(peer, encounter, revision)
    check(Receiver(peer, SiteLedger()).review_action(revision) == "unchanged", "hold_for_review")
    gate.current()


def comparison_facts(encounter, revision):
    # The caller can return "unavailable" on failure. Roll back any tentative
    # evidence, keeping the earlier audit of the frozen file in the outer transaction.
    with SiteLedger().transaction():
        cfg, uid, gate, peer = _billing_peer(encounter)
        _require_evidence(peer, encounter, revision)
        return _read_projection(encounter, cfg, uid, gate, peer)


@frappe.whitelist(methods=["POST"])
def review(encounter):
    require(config("practice"))
    from .billing import billing_facts

    facts = billing_facts(encounter)
    return {"revision": facts.revision, "diagnosis_count": len(facts.diagnoses)}


@frappe.whitelist(methods=["POST"])
def review_status(encounter, revision):
    from .site import _registry_link

    cfg = config("practice")
    require(cfg)
    uid = link_for(cfg, encounter)
    # Never hold exchange control while waiting for a batch being updated
    # by an acknowledgment or a portal reference.
    submitted = _transmitted(encounter, revision)
    _registry_link(cfg["links"][uid]["subscriber"], ())
    gate = locked(cfg)
    peer = channel(cfg, uid, gate.version())
    # A billing operator may inspect an existing hold on an ended link.
    reader = Receiver(peer, SiteLedger(), authorize_review=lambda scope: scope == peer.scope)
    _require_evidence(peer, encounter, revision)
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
        # Submission clears draft child rows and writes the authoritative
        # reverse link to each submitted case in the same transaction.
        check(
            batch.docstatus == 1
            and batch.name == case.claim_batch
            and batch.claim_count
            and batch.phi_snapshot_ref
            and batch.frozen_billing,
            "invalid_batch",
        )
        if batch.portal_reference:
            check(batch.file_sha256 and batch.upload_file_sha256 == batch.file_sha256, "invalid_batch")
            sent = True
    return sent
