"""Synthetic implementation of the openChart billing facts read."""

import json
import re
from dataclasses import replace
from datetime import datetime, timedelta
from hashlib import sha256
from uuid import NAMESPACE_URL, uuid5
from zoneinfo import ZoneInfo

from open_practice.charting import CONTRACT, ICD_10_CM, ClinicalDocumentationPending, read_billing_facts
from open_practice.clinical_handoff import (
    SCHEMA_SHA256, BillingSession, ClinicalLink, CapabilityUnavailable, ClinicalRefusal, read_final_visit, supports_billing,
)


ISSUER = "openchart-test"
FLU_ENCOUNTER_PREFIX = "OC-MOCK-FLU-"
REGISTRY_FLU_PREFIX = FLU_ENCOUNTER_PREFIX + "REG-"
REGISTRY_FLU_ENCOUNTER = re.compile(
    rf"{REGISTRY_FLU_PREFIX}([0-9]{{6}})-([0-9]{{8}}T[0-9]{{4}})-([a-f0-9]{{64}})"
)
DESK_ENCOUNTER_PREFIX = "OC-MOCK-DESK-"
DESK_ENCOUNTER = re.compile(rf"{DESK_ENCOUNTER_PREFIX}(00000[1-4])-([0-9]{{8}}T[0-9]{{4}})")
DEMO_PATIENT = re.compile(r"demo-0([1-4])")


def is_ready_demo_appointment(appointment):
    return (
        appointment.get("stage") == "wrapped"
        and appointment.get("location") == "clinic"
        and appointment.get("mode") == "in-person"
        and DEMO_PATIENT.fullmatch(appointment.get("patient") or "") is not None
    )


def desk_encounter_reference(appointment):
    if not is_ready_demo_appointment(appointment):
        raise ValueError("Mock billing requires a wrapped in-person appointment for a demo patient at Demo clinic.")
    number = int(DEMO_PATIENT.fullmatch(appointment["patient"])[1])
    start = datetime.fromisoformat(f'{appointment["day"]}T{appointment["slot"]}')
    return f"{DESK_ENCOUNTER_PREFIX}{number:06d}-{start:%Y%m%dT%H%M}"


def registry_flu_encounter_reference(appointment, day, slot, subscriber):
    visit = re.fullmatch(r"visit-([a-f0-9]{64})", appointment or "")
    member = re.fullmatch(r"BILLING-TEST-([0-9]{6})", subscriber or "")
    if not visit or not member or not 1 <= int(member[1]) <= 25:
        raise ValueError("This booking requires a linked mock openChart subscriber.")
    start = datetime.fromisoformat(f"{day}T{slot}")
    return f"{REGISTRY_FLU_PREFIX}{member[1]}-{start:%Y%m%dT%H%M}-{visit[1]}"


def _fixture_visit(encounter_ref):
    reference = encounter_ref or ""
    match = DESK_ENCOUNTER.fullmatch(reference) or REGISTRY_FLU_ENCOUNTER.fullmatch(reference)
    if match:
        number, appointment_start = match.groups()[:2]
        if not 1 <= int(number) <= 25:
            raise ValueError("Choose a valid mock openChart subscriber.")
        start = datetime.strptime(appointment_start, "%Y%m%dT%H%M").replace(tzinfo=ZoneInfo("America/Denver"))
        signed_at = (start + timedelta(hours=1)).isoformat()
        start_at = start.isoformat()
    else:
        match = re.fullmatch(r"OC-MOCK-(?:FLU-)?([0-9]{6})", encounter_ref or "")
        if not match or not 1 <= int(match.group(1)) <= 25:
            raise ValueError("Choose a mock openChart encounter with an OC-MOCK or OC-MOCK-FLU reference numbered 000001 through 000025.")
        number = match.group(1)
        start_at = "2026-11-20T10:00:00-07:00"
        signed_at = "2026-11-20T11:00:00-07:00"
    return number, start_at, signed_at


def _envelope(encounter_ref, kind):
    number, _, signed_at = _fixture_visit(encounter_ref)
    identity = f"{ISSUER}:{encounter_ref}:1"
    if kind != "facts.result":
        identity += ":" + kind
    return {
        "contract": CONTRACT,
        "contract_version": "1.0",
        "message_id": str(uuid5(NAMESPACE_URL, identity)),
        "message_type": kind,
        "issued_at": (datetime.fromisoformat(signed_at) + timedelta(hours=1)).isoformat(),
        "issuer": ISSUER,
        "link_id": str(uuid5(NAMESPACE_URL, f"{ISSUER}:billing-link:{number}")),
        "subject": {
            "openpractice_patient": {"issuer": "openpractice-test", "namespace": "openpractice", "value": f"BILLING-TEST-{number}"},
            "ehr_patient": {"issuer": ISSUER, "namespace": "openchart", "value": f"OC-PATIENT-{number}"},
        },
    }


def _first_mock_response(encounter_ref):
    _, start_at, signed_at = _fixture_visit(encounter_ref)
    diagnoses = ("Z23",) if encounter_ref.startswith(FLU_ENCOUNTER_PREFIX) else ("E11.9", "I10")
    return {
        **_envelope(encounter_ref, "facts.result"),
        "payload": {
            "result": "facts",
            "encounter": {
                "id": encounter_ref,
                "version": 1,
                "status": "finished",
                "period": {"start": start_at},
            },
            "documentation_final": {
                "final": True,
                "signer_ref": "OC-TEST-CLINICIAN",
                "signed_at": signed_at,
            },
            "conditions": [
                {
                    "id": f"{encounter_ref}-DX-{rank}",
                    "version": 1,
                    "category": "encounter-diagnosis",
                    "code": {"system": ICD_10_CM, "code": code},
                    "rank": rank,
                    "encounter_ref": encounter_ref,
                }
                for rank, code in enumerate(diagnoses, start=1)
            ],
        },
    }


def _test_config():
    # The portable exporter also runs outside Frappe, with the original signed fixtures.
    try:
        import frappe
    except ModuleNotFoundError as error:
        if error.name != "frappe":
            raise
        return {}

    config = getattr(frappe, "conf", None)
    if not config:
        return {}
    return config


def _unsigned_fixture(encounter_ref):
    config = _test_config()
    if config.get("open_practice_novitas_test") != 1:
        return False
    pending = config.get("open_practice_mock_unsigned_encounters", [])
    if not isinstance(pending, list) or not all(isinstance(ref, str) and ref for ref in pending):
        raise ValueError("Configure a list of unsigned synthetic encounter references.")
    return encounter_ref in pending


def read_mock_response(encounter_ref):
    response = _first_mock_response(encounter_ref)
    if _unsigned_fixture(encounter_ref):
        response["payload"]["documentation_final"] = {"final": False}
        response["payload"].pop("conditions")
    elif ("open_practice_mock_clinical_facts" in _test_config()
          and encounter_ref.startswith(FLU_ENCOUNTER_PREFIX)):
        response["payload"]["procedures"] = [_procedure(encounter_ref)]
    return response


def _procedure(encounter_ref):
    """Fixed service in the synthetic flu fixture. No coding inferred from a diagnosis."""
    _, start, _ = _fixture_visit(encounter_ref)
    return {
        "id": encounter_ref + "-PX-1", "version": 1, "encounter_ref": encounter_ref,
        "code": {"system": "urn:openpractice:test:hcpcs", "code": "G0008"},
        "quantity": 1, "performed": start, "performer_ref": "OC-TEST-CLINICIAN",
    }


def _linked_patient(encounter_ref):
    number, _, _ = _fixture_visit(encounter_ref)
    return ClinicalLink(
        str(uuid5(NAMESPACE_URL, f"{ISSUER}:billing-link:{number}")),
        ("openpractice-test", "openpractice", "BILLING-TEST-" + number),
        (ISSUER, "openchart", "OC-PATIENT-" + number),
    )


class MockClinicalPeer:
    """In-process fixture for the three clinical messages. No network credentials."""

    def __init__(self, encounter_ref, supported):
        self.encounter_ref = encounter_ref
        self.supported = supported

    def active_billing_session(self):
        link = _linked_patient(self.encounter_ref)
        config = _test_config()
        inactive = config.get("open_practice_mock_inactive_links", [])
        if not isinstance(inactive, list) or any(not isinstance(key, str) or not key for key in inactive):
            raise ClinicalRefusal()
        if link.link_id in inactive:
            return None
        return BillingSession(ISSUER, link, "billing", CONTRACT, "1.0", SCHEMA_SHA256)

    def capability(self):
        return {
            **_envelope(self.encounter_ref, "capability.result"),
            "payload": {"billable_facts_supported": self.supported},
        }

    def final_notification(self):
        if not self.active_billing_session() or not self.supported:
            raise ClinicalRefusal("permission_denied")
        if _unsigned_fixture(self.encounter_ref):
            raise ClinicalDocumentationPending("Waiting for signed clinical documentation.")
        return {
            **_envelope(self.encounter_ref, "encounter.documentation_final"),
            "payload": {"resource_refs": [
                {"resource_type": "Encounter", "id": self.encounter_ref, "version": 1},
            ]},
        }

    def read_facts(self, encounter_ref, *, purpose):
        if purpose != "billing" or encounter_ref != self.encounter_ref or not self.active_billing_session():
            raise ClinicalRefusal("permission_denied")
        if not self.supported:
            return {**_envelope(encounter_ref, "facts.result"), "payload": {"result": "no_billable_facts"}}
        return read_mock_response(encounter_ref)


def _current_read(encounter_ref):
    config = _test_config()
    key = "open_practice_mock_clinical_facts"
    if "open_practice_manual_charge_entry" in config and (
        config["open_practice_manual_charge_entry"] != "linked" or key not in config
    ):
        raise ClinicalRefusal()
    if key not in config:
        # Existing portable files contain local synthetic inputs, with no peer or wire traffic.
        if "open_practice_mock_inactive_links" in config:
            raise ClinicalRefusal()
        response = read_mock_response(encounter_ref)
        if isinstance(response, dict) and isinstance(response.get("payload"), dict) and "procedures" in response["payload"]:
            raise ClinicalRefusal()
        return response
    peer, schema = _configured_peer(encounter_ref, config)
    try:
        response = read_final_visit(peer, _linked_patient(encounter_ref), encounter_ref, schema)
    except CapabilityUnavailable:
        # An unsupported chart can never override a known unsigned documentation hold.
        if config.get("open_practice_manual_charge_entry") == "linked" and _unsigned_fixture(encounter_ref):
            raise ClinicalDocumentationPending("Waiting for signed clinical documentation.") from None
        raise
    payload = response["payload"]
    if (payload["result"] == "facts" and encounter_ref.startswith(FLU_ENCOUNTER_PREFIX)
            and "procedures" not in payload):
        raise ClinicalRefusal()
    return response


def _configured_peer(encounter_ref, config):
    options = config.get("open_practice_mock_clinical_facts")
    if (config.get("open_practice_novitas_test") != 1 or not isinstance(options, dict)
            or set(options) != {"schema_path", "billable_facts_supported"}
            or not isinstance(options["schema_path"], str)
            or type(options["billable_facts_supported"]) is not bool):
        raise ClinicalRefusal()
    return MockClinicalPeer(encounter_ref, options["billable_facts_supported"]), options["schema_path"]


def unsupported_visit(encounter_ref, config):
    """Synthetic binding only. Do not fetch facts or infer a diagnosis from this reference."""
    peer, schema = _configured_peer(encounter_ref, config)
    link = _linked_patient(encounter_ref)
    if _unsigned_fixture(encounter_ref) or supports_billing(peer, link, schema) is not False:
        raise ClinicalRefusal()
    _, start, _ = _fixture_visit(encounter_ref)
    return link.practice_patient[2], datetime.fromisoformat(start).date()


def _include_procedure(facts, procedure):
    # Never let approval of a diagnosis-only draft authorize a new procedure (or vice versa).
    encoded = json.dumps([facts.revision, procedure], sort_keys=True, separators=(",", ":")).encode()
    return replace(facts, revision=sha256(encoded).hexdigest(),
                   procedures=((procedure["code"]["code"], procedure["quantity"]),))


def _approved_revisions(encounter_ref, original):
    yield original.revision
    if encounter_ref.startswith(FLU_ENCOUNTER_PREFIX):
        yield _include_procedure(original, _procedure(encounter_ref)).revision


def _matches_handoff(response, original):
    binding = ("contract", "contract_version", "message_type", "issuer", "link_id", "subject")
    return (isinstance(response, dict) and response.keys() == original.keys()
            and all(response.get(key) == original[key] for key in binding))


def _valid_mock_revision(original, latest):
    """An existing Condition cannot change its code or rank without a new version."""
    prior = {row["id"]: row for row in original["conditions"]}
    seen = set()
    for row in latest["conditions"]:
        key = row["id"]
        if key in seen or key not in prior or set(row) != set(prior[key]):
            return False
        seen.add(key)
        old = prior[key]
        if row["version"] < old["version"] or (row["version"] == old["version"] and row != old):
            return False
    return True


def _verified_mock_facts(encounter_ref, response, original):
    """This mock has one known clinician and a closed diagnosis-only read profile."""
    payload = response["payload"]
    if "procedures" in payload:
        if not encounter_ref.startswith(FLU_ENCOUNTER_PREFIX) or payload["procedures"] != [_procedure(encounter_ref)]:
            raise ClinicalRefusal()
        diagnosis_payload = {key: value for key, value in payload.items() if key != "procedures"}
        facts = read_billing_facts(encounter_ref, {**response, "payload": diagnosis_payload})
        procedure, = payload["procedures"]
        facts = _include_procedure(facts, procedure)
    else:
        facts = read_billing_facts(encounter_ref, response)
    signed = payload["documentation_final"]
    if signed["signer_ref"] != original["documentation_final"]["signer_ref"]:
        raise ClinicalDocumentationPending("The mock chart requires a known clinician signer.")
    encounter = payload["encounter"]
    if (signed.keys() != original["documentation_final"].keys()
            or encounter.keys() != original["encounter"].keys()
            or encounter["period"] != original["encounter"]["period"]
            or not _valid_mock_revision(original, payload)):
        raise ValueError("The charting response does not match the linked billing facts.")
    return facts


def compare_mock_diagnoses(encounter_ref, subscriber_ref, revision, submitted):
    """Compare a released mock encounter with a fresh signed read. Never cache the read."""
    unavailable = {"status": "unavailable", "current": []}
    try:
        # These fixtures issued version 1 at approval. Prove the original link before
        # asking for the current facts. The submitted codes always come from the 837P.
        first = _first_mock_response(encounter_ref)
        approved = read_billing_facts(encounter_ref, first)
        if (approved.subscriber_ref != subscriber_ref
                or revision not in _approved_revisions(encounter_ref, approved)
                or list(approved.diagnoses) != submitted):
            return unavailable
        fresh = _current_read(encounter_ref)
        if not _matches_handoff(fresh, first):
            return unavailable
        payload = fresh["payload"]
        if payload == {"result": "no_billable_facts"}:
            return {"status": "no_billable_facts", "current": []}
        facts = _verified_mock_facts(encounter_ref, fresh, first["payload"])
    except (AttributeError, KeyError, OSError, TypeError, ValueError):
        return unavailable

    # X12 omits ICD-10-CM punctuation. Compare codes in the same display format.
    current = [code if len(code) == 3 or "." in code else code[:3] + "." + code[3:] for code in facts.diagnoses]
    return {"status": "unchanged" if submitted == current else "changed", "current": current}


def read_mock_billing_facts(encounter_ref):
    return read_mock_source(encounter_ref)[0]


def read_mock_source(encounter_ref):
    """Keep the exact validated message alongside the revision for the synthetic journal."""
    response = _current_read(encounter_ref)
    expected = _first_mock_response(encounter_ref)
    if not _matches_handoff(response, expected):
        raise ValueError("The charting response does not match the linked encounter.")
    try:
        return _verified_mock_facts(encounter_ref, response, expected["payload"]), response, _linked_patient(encounter_ref)
    except (AttributeError, KeyError, TypeError, OverflowError):
        raise ValueError("The charting response could not be verified.") from None
