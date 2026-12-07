"""Registry-side controlled effects for a retired duplicate's gateway link."""

from dataclasses import asdict, dataclass
from datetime import datetime, timezone
import json

import frappe

from . import audit, effects, patients, privacy, reviews, same_person
from .dependencies import EVIDENCE, GatewayLink, GatewayNotice, gateway_handoff_action, inactive_gateway_access
from .fact_commands import practice_calendar_day
from .frappe_context import authorize_request
from .transport import ApiFault, closed_fields, opaque_id


CAPABILITY = "patient.gateway.handoff"
WORK = "Registry Gateway Handoff"
REQUEST = "gateway_link_request"
REVOKE = "gateway_link_revocation"
_CAPABILITIES = {
    "urgent_escalation", "billing_contact", "own_records_access", "clinical_messaging_nonurgent",
    "scheduling_new_nonurgent", "medical_ai_consult", "administrative_questions",
    "demographic_change_proposal", "coverage_change_proposal",
}


@dataclass(frozen=True)
class ControlledGateway:
    link: GatewayLink
    verification: dict | None
    granted: tuple[str, ...]
    notice: GatewayNotice | None


def _enabled():
    return frappe.conf.get("registry_bench_acceptance") in (1, "1")


def review_actor(practice, *, for_update=False):
    if not _enabled():
        raise ApiFault(403, "permission_denied")
    return authorize_request(practice_id=practice, capability=CAPABILITY, for_update=for_update)


def _utc(value):
    result = datetime.fromisoformat(value)
    if result.tzinfo is None:
        raise ValueError("Gateway evidence requires a timezone.")
    return result.astimezone(timezone.utc)


def _account(value):
    if not isinstance(value, list) or len(value) != 3 or value[1] != "healthlinc":
        raise ValueError("Invalid gateway account reference.")
    return tuple(opaque_id(part) for part in value)


def _read_evidence(practice, patient_id, now):
    if not _enabled():
        return None
    row = frappe.db.get_value(EVIDENCE, {"practice": practice, "patient": patient_id},
                              ["valid_until", "gateway_evidence_json"], as_dict=True, for_update=True)
    if not row or row.valid_until <= now.replace(tzinfo=None) or not row.gateway_evidence_json:
        return None
    try:
        raw = json.loads(row.gateway_evidence_json)
        closed_fields(raw, {"state"}, {"link_ref", "account", "request_ref", "verification", "granted", "notice"})
        state = raw["state"]
        if state == "none" and {"account", "link_ref", "request_ref"}.isdisjoint(raw):
            link = GatewayLink(state)
        elif state in ("active", "pending", "revoked"):
            link = GatewayLink(state, opaque_id(raw["link_ref"]), _account(raw["account"]),
                               opaque_id(raw["request_ref"]) if "request_ref" in raw else None)
        else:
            return None
        granted = raw.get("granted", [])
        if not isinstance(granted, list) or any(capability not in _CAPABILITIES for capability in granted):
            return None
        verification = raw.get("verification")
        if verification is not None:
            closed_fields(verification, {"method", "evidence_ref", "verified_at", "account", "patient_id"})
            if (verification["method"] != "identity_document_and_prior_record"
                    or opaque_id(verification["patient_id"]) != patient_id or _utc(verification["verified_at"]) > now):
                verification = None
            else:
                opaque_id(verification["evidence_ref"])
                _account(verification["account"])
        notice = None
        if "notice" in raw:
            evidence = raw["notice"]
            closed_fields(evidence, set(), {"policy_ref", "grace_seconds", "delivered_at", "outcome",
                                           "permitted_channel", "continuity_until"})
            limit = evidence.get("grace_seconds")
            policy = opaque_id(evidence["policy_ref"]) if "policy_ref" in evidence else None
            delivered = None
            if evidence.get("outcome") == "delivered" and evidence.get("permitted_channel") is True:
                delivered = _utc(evidence["delivered_at"])
                if delivered > now:
                    delivered = None
            continuity = _utc(evidence["continuity_until"]) if "continuity_until" in evidence else None
            notice = GatewayNotice(policy, limit if type(limit) is int and limit >= 0 else None,
                                   delivered, continuity)
        return ControlledGateway(link, verification, tuple(granted), notice)
    except (ApiFault, AttributeError, KeyError, TypeError, ValueError):
        return None


def record_retirement(actor, duplicate, staying, review_id, effective_on, *, tokens, request_id):
    """Record the old link's identity with the same transaction as duplicate retirement."""
    practice = actor.practice_id
    prior = _read_evidence(practice, duplicate, datetime.now(timezone.utc))
    if prior is None or prior.link.state != "active":
        return None
    handoff = tokens.fingerprint("gateway-retirement-handoff", [practice, review_id])
    event = audit.record_event(
        actor, action="record_gateway_retirement_handoff", request_id=request_id, subjects=[handoff, duplicate, staying],
        after={"retirement_review": review_id, "prior_link_ref": prior.link.link_ref, "account": list(prior.link.account)},
    )
    frappe.get_doc({
        "doctype": WORK, "practice": practice, "duplicate_patient": duplicate, "staying_patient": staying,
        "effective_on": effective_on, "owner_roster": actor.roster_id, "binding_event": event,
    }).insert(ignore_permissions=True, set_name=handoff)
    audit.record_held_work(actor, [(WORK, handoff)], request_id=request_id)
    return handoff


def _load(actor, value):
    practice = actor.practice_id
    work = frappe.db.get_value(WORK, {"name": opaque_id(value), "practice": practice}, "*",
                               as_dict=True, for_update=True)
    if not work:
        raise ApiFault(404, "not_found")
    duplicate = patients.get_patient(practice, work.duplicate_patient)
    staying = patients.get_patient(practice, work.staying_patient)
    if actor.roster_id not in reviews.readable_roster(practice, {duplicate["office_id"], staying["office_id"]}):
        raise ApiFault(404, "not_found")
    binding = audit.read_event_after(practice, work.binding_event, action="record_gateway_retirement_handoff",
                                     subjects=[work.name, work.duplicate_patient, work.staying_patient])
    return work, duplicate, staying, binding


def _workflow(actor, work, duplicate, staying, binding):
    practice = actor.practice_id
    now = datetime.now(timezone.utc)
    previous = _read_evidence(practice, work.duplicate_patient, now)
    proposed = _read_evidence(practice, work.staying_patient, now)
    expected = binding["prior_link_ref"], tuple(binding["account"])
    old = previous.link if previous and (previous.link.link_ref, previous.link.account) == expected else None
    new = proposed.link if proposed else None
    verification = proposed.verification if proposed else None
    if verification and tuple(verification["account"]) != expected[1]:
        verification = None
    group = same_person.members(practice, duplicate["party_id"])
    retired = (
        not duplicate["active"] and str(work.effective_on) == duplicate.get("deactivated_on")
        and duplicate.get("deactivation_reason") == "duplicate"
        and frappe.db.exists("Registry Person Link Review", {
            "name": binding["retirement_review"], "practice": practice, "kind": "duplicate_retirement",
            "state": "approved", "party_a": duplicate["party_id"], "party_b": staying["party_id"],
        })
    )
    action = "held"
    access = None
    if old and old.state == "revoked":
        action = "link_revoked"
    elif old and old.state == "active":
        access = (inactive_gateway_access(previous.granted, previous.notice, now) if retired
                  else {"granted": sorted(previous.granted), "withheld": {}})
        if duplicate["active"] and practice_calendar_day(practice) < str(work.effective_on):
            action = "pending_effective_date"
        elif retired and staying["active"] and staying["party_id"] in group:
            action = ("awaiting_revocation" if work.revocation_intent else
                      gateway_handoff_action(old, new, verified=verification is not None, request_ref=work.request_intent))
    can_decide = (action in {"request_replacement", "revoke_prior"}
                  and same_person.protected_members(practice, actor.party_id).isdisjoint(group))
    basis = {
        "duplicate_revision": duplicate["revision"], "staying_revision": staying["revision"], "group": sorted(group),
        "prior": asdict(old) if old else None, "staying": asdict(new) if new else None, "verification": verification,
        "request": work.request_intent, "revocation": work.revocation_intent,
    }
    return action, can_decide, access, basis


def _scope(actor, work_id):
    return [actor.practice_id, actor.roster_id, frappe.session.sid, work_id]


def read(payload, practice, request_id, *, tokens):
    closed_fields(payload, {"practice_id", "handoff_id"})
    actor = review_actor(practice, for_update=True)
    work, duplicate, staying, binding = _load(actor, payload["handoff_id"])
    action, can_decide, access, basis = _workflow(actor, work, duplicate, staying, binding)
    audit.record_event(actor, action="read_gateway_retirement_handoff", request_id=request_id,
                       subjects=[work.name, work.duplicate_patient, work.staying_patient])
    fields = ("patient_id", "legal_name", "birth_date")
    return {
        "handoff_id": work.name, "action": action, "effective_on": str(work.effective_on),
        "duplicate": {field: duplicate[field] for field in fields}, "staying": {field: staying[field] for field in fields},
        "prior_access": access, "can_decide": can_decide,
        "restriction_codes": privacy.export_restriction_codes(
            practice, duplicate["party_id"], "patient", practice_calendar_day(practice),
        ) if access is not None else [],
        "verification_ref": basis["verification"]["evidence_ref"] if basis["verification"] else None,
        "proof": tokens.seal("gateway-handoff", _scope(actor, work.name),
                             {"action": action, "basis": tokens.fingerprint("gateway-handoff-basis", basis)})
        if can_decide else None,
    }


def decide(payload, practice, request_id, *, tokens):
    closed_fields(payload, {"practice_id", "handoff_id", "decision", "confirmed_comparison", "proof"})
    decision = payload["decision"]
    if decision not in ("request_replacement", "revoke_prior") or payload["confirmed_comparison"] is not True:
        raise ApiFault(400, "invalid_request")
    actor = review_actor(practice, for_update=True)
    work, duplicate, staying, binding = _load(actor, payload["handoff_id"])
    request = decision == "request_replacement"
    kind = REQUEST if request else REVOKE
    saved = work.request_intent if request else work.revocation_intent
    signature = tokens.fingerprint("gateway-handoff-decision", [actor.roster_id, payload])
    if saved and signature == (work.request_digest if request else work.revocation_digest):
        return {"handoff_id": work.name, "intent_id": saved, "status": "queued"}
    action, can_decide, _, basis = _workflow(actor, work, duplicate, staying, binding)
    if not can_decide or action != decision:
        raise ApiFault(409, "action_held")
    expected = {"action": action, "basis": tokens.fingerprint("gateway-handoff-basis", basis)}
    if tokens.open(payload["proof"], "gateway-handoff", _scope(actor, work.name)) != expected:
        raise ApiFault(409, "stale_revision")

    intent = tokens.fingerprint("gateway-handoff-intent", [practice, work.name, kind])
    details = {"contract": "openpractice-registry-effects/1.0", "intent": kind, "handoff_id": work.name,
               "prior_link_ref": binding["prior_link_ref"], "staying_patient": work.staying_patient}
    if request:
        details["verification"] = basis["verification"]
    else:
        details.update(replacement_link_ref=basis["staying"]["link_ref"], cause="duplicate_retirement")
    event = audit.record_event(
        actor, action="queue_gateway_retirement_intent", request_id=request_id, subjects=[intent, work.name, work.binding_event],
        reason_code=decision, after=details,
    )
    frappe.get_doc({
        "doctype": effects.INTENT, "practice": practice, "patient": work.staying_patient if request else work.duplicate_patient,
        "kind": kind, "source_event": work.binding_event, "audit_event": event,
    }).insert(ignore_permissions=True, set_name=intent)
    frappe.db.set_value(WORK, work.name, {"request_intent": intent, "request_digest": signature}
                        if request else {"revocation_intent": intent, "revocation_digest": signature})
    audit.record_held_work(actor, [(WORK, work.name), (effects.INTENT, intent)], request_id=request_id)
    return {"handoff_id": work.name, "intent_id": intent, "status": "queued"}
