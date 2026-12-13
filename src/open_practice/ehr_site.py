"""Clinical facts in the practice site's own transaction. No claim writes on receipt."""

import frappe

from .clinical_facts import Receiver
from .ehr_admission import check, locked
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
    # Recheck inside the transaction. Expiry loses even to a replay in flight.
    gate.admit(peer, message)
    return response(result)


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
    return reader.review_action(revision)
