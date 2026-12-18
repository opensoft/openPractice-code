"""EB-13. Consume a signed-visit notification from a billing-authorized EHR channel.

The transport supplies the authenticated context independently of message content.
Only a synthetic transport is connected. No database, delivery queue or network client.
"""

from dataclasses import dataclass

from open_practice.charting import CONTRACT, ClinicalDocumentationPending, has_final_signature
from open_practice.ehr_contract import (
    VERSION, EhrRefusal as ClinicalRefusal, call_peer, load_validator, require_version,
)


SCHEMA_SHA256 = "9ae9648bd803f3bae6ee04fc0123409b741b8466a9a013f19d4dd91def07900d"


class CapabilityUnavailable(ValueError):
    """An admitted peer explicitly reported no clinical billing capability."""


@dataclass(frozen=True)
class ClinicalLink:
    link_id: str
    practice_patient: tuple[str, str, str]
    ehr_patient: tuple[str, str, str]

    def matches(self, message):
        subject = message["subject"]
        return (
            message["link_id"] == self.link_id
            and message["issuer"] == self.ehr_patient[0]
            and _identity(subject["openpractice_patient"]) == self.practice_patient
            and _identity(subject["ehr_patient"]) == self.ehr_patient
        )


def _identity(reference):
    return reference["issuer"], reference["namespace"], reference["value"]


@dataclass(frozen=True)
class BillingSession:
    """Out-of-band access for one active link, obtained from the trusted transport."""

    issuer: str
    link: ClinicalLink
    purpose: str
    contract: str
    version: str
    schema_sha256: str


def _require_access(peer, link):
    session = call_peer(peer.active_billing_session)
    if (not isinstance(session, BillingSession) or session.purpose != "billing"
            or session.link != link or session.issuer != link.ehr_patient[0]
            or link.practice_patient[1] != "openpractice"):
        raise ClinicalRefusal("permission_denied")
    require_version(session.version)
    if session.contract != CONTRACT or session.schema_sha256 != SCHEMA_SHA256:
        raise ClinicalRefusal()


def _receive(message, kind, link, validator):
    if not isinstance(message, dict):
        raise ClinicalRefusal()
    require_version(message.get("contract_version"))
    if message.get("message_type") != kind or not validator.is_valid(message):
        raise ClinicalRefusal()
    if not link.matches(message):
        raise ClinicalRefusal("permission_denied")
    return message["payload"]


def _pointer(payload, encounter_ref):
    # The mock publishes one Encounter pointer. Never follow a supplied foreign ID.
    if set(payload) != {"resource_refs"} or len(payload["resource_refs"]) != 1:
        raise ClinicalRefusal()
    pointer, = payload["resource_refs"]
    if (pointer["resource_type"] != "Encounter" or pointer["id"] != encounter_ref
            or type(pointer["version"]) is not int or not encounter_ref.strip()):
        raise ClinicalRefusal()
    return pointer["version"]


def supports_billing(peer, link, schema_path):
    """A negative capability is distinct from an unavailable chart or an empty facts result."""
    supported, _ = _billing_capability(peer, link, schema_path)
    return supported


def _billing_capability(peer, link, schema_path):
    _require_access(peer, link)
    validator = load_validator(schema_path, SCHEMA_SHA256)
    capability = _receive(call_peer(peer.capability), "capability.result", link, validator)
    _require_access(peer, link)
    return capability["billable_facts_supported"], validator


def read_final_visit(peer, link, encounter_ref, schema_path):
    """Check access at each operation and again after the read to catch a revoked link."""
    supported, validator = _billing_capability(peer, link, schema_path)
    if not supported:
        raise CapabilityUnavailable("The linked chart does not supply billable facts.")

    notification = _receive(call_peer(peer.final_notification), "encounter.documentation_final", link, validator)
    version = _pointer(notification, encounter_ref)

    _require_access(peer, link)
    message = call_peer(peer.read_facts, encounter_ref, purpose="billing")
    _require_access(peer, link)
    payload = _receive(message, "facts.result", link, validator)
    if payload == {"result": "no_billable_facts"}:
        return message
    encounter = payload.get("encounter", {})
    if (payload["result"] != "facts" or encounter.get("id") != encounter_ref
            or encounter.get("version") != version or type(encounter.get("version")) is not int):
        raise ClinicalRefusal()
    if encounter.get("status") != "finished" or not has_final_signature(payload.get("documentation_final")):
        raise ClinicalDocumentationPending("Waiting for signed clinical documentation.")
    for kind in ("conditions", "procedures"):
        if any(item["encounter_ref"] != encounter_ref for item in payload.get(kind, [])):
            raise ClinicalRefusal()
    return message
