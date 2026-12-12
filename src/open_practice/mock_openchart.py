"""Synthetic implementation of the openChart billing facts read."""

import re
from datetime import datetime, timedelta
from uuid import NAMESPACE_URL, uuid5
from zoneinfo import ZoneInfo

from open_practice.charting import CONTRACT, ICD_10_CM, read_billing_facts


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


def _first_mock_response(encounter_ref):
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
    diagnoses = ("Z23",) if encounter_ref.startswith(FLU_ENCOUNTER_PREFIX) else ("E11.9", "I10")
    return {
        "contract": CONTRACT,
        "contract_version": "1.0",
        "message_id": str(uuid5(NAMESPACE_URL, f"{ISSUER}:{encounter_ref}:1")),
        "message_type": "facts.result",
        "issued_at": (datetime.fromisoformat(signed_at) + timedelta(hours=1)).isoformat(),
        "issuer": ISSUER,
        "link_id": str(uuid5(NAMESPACE_URL, f"{ISSUER}:billing-link:{number}")),
        "subject": {
            "openpractice_patient": {"issuer": "openpractice-test", "namespace": "openpractice", "value": f"BILLING-TEST-{number}"},
            "ehr_patient": {"issuer": ISSUER, "namespace": "openchart", "value": f"OC-PATIENT-{number}"},
        },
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


def read_mock_response(encounter_ref):
    return _first_mock_response(encounter_ref)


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


def compare_mock_diagnoses(encounter_ref, subscriber_ref, revision, submitted):
    """Compare a released mock encounter with a fresh signed read. Never cache the read."""
    unavailable = {"status": "unavailable", "current": []}
    try:
        # These fixtures issued version 1 at approval. Prove the original link before
        # asking for the current facts. The submitted codes always come from the 837P.
        first = _first_mock_response(encounter_ref)
        approved = read_billing_facts(encounter_ref, first)
        if (approved.subscriber_ref != subscriber_ref or approved.revision != revision
                or list(approved.diagnoses) != submitted):
            return unavailable
        fresh = read_mock_response(encounter_ref)
        binding = ("contract", "contract_version", "message_type", "issuer", "link_id", "subject")
        if any(fresh[key] != first[key] for key in binding):
            return unavailable
        payload = fresh["payload"]
        if payload == {"result": "no_billable_facts"}:
            return {"status": "no_billable_facts", "current": []}
        facts = read_billing_facts(encounter_ref, fresh)
        original = first["payload"]
        if (payload["encounter"]["period"]["start"] != original["encounter"]["period"]["start"]
                or not _valid_mock_revision(original, payload)):
            return unavailable
    except (AttributeError, KeyError, OSError, TypeError, ValueError):
        return unavailable

    # X12 omits ICD-10-CM punctuation. Compare codes in the same display format.
    current = [code if len(code) == 3 or "." in code else code[:3] + "." + code[3:] for code in facts.diagnoses]
    return {"status": "unchanged" if submitted == current else "changed", "current": current}


def read_mock_billing_facts(encounter_ref):
    return read_billing_facts(encounter_ref, read_mock_response(encounter_ref))
