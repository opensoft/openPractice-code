"""Read the billing subset of a charting system's clinical facts response."""

import re
from dataclasses import dataclass
from datetime import date, datetime
from hashlib import sha256


CONTRACT = "openpractice-ehr-clinical-facts"
ICD_10_CM = "http://hl7.org/fhir/sid/icd-10-cm"
SIGNATURE_TIMESTAMP = re.compile(
    r"(?P<calendar_time>[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2})(?:\.[0-9]+)?"
    r"(?:Z|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class BillingFacts:
    subscriber_ref: str
    service_date: date
    diagnoses: tuple[str, ...]
    revision: str
    procedures: tuple[tuple[str, int], ...] = ()


class ClinicalDocumentationPending(ValueError):
    """The encounter matches but a valid final clinician signature is missing."""


def has_final_signature(documentation):
    if not isinstance(documentation, dict) or documentation.get("final") is not True:
        return False
    signer = documentation.get("signer_ref")
    signed_at = documentation.get("signed_at")
    if not isinstance(signer, str) or not signer.strip() or len(signer) > 128 or not isinstance(signed_at, str):
        return False
    timestamp = SIGNATURE_TIMESTAMP.fullmatch(signed_at)
    if timestamp is None:
        return False
    try:
        datetime.fromisoformat(timestamp["calendar_time"].upper())
    except ValueError:
        return False
    return True


def _is_positive_integer(value):
    return type(value) is int and value > 0


def _is_versioned_reference(resource):
    if not isinstance(resource, dict):
        return False
    reference = resource.get("id")
    return (
        isinstance(reference, str)
        and bool(reference.strip())
        and len(reference) <= 128
        and _is_positive_integer(resource.get("version"))
    )


def read_billing_facts(encounter_ref, response):
    if (response.get("contract"), response.get("contract_version"), response.get("message_type")) != (
        CONTRACT, "1.0", "facts.result"
    ):
        raise ValueError("The charting adapter did not return an admitted billing facts response.")
    return _project_billing_facts(encounter_ref, response)


def _project_billing_facts(encounter_ref, response):
    """Share projection with the authenticated clinical-facts receiver."""
    payload = response.get("payload") or {}
    encounter = payload.get("encounter") or {}
    if (
        payload.get("result") != "facts"
        or not isinstance(encounter, dict)
        or encounter.get("id") != encounter_ref
        or encounter.get("status") != "finished"
    ):
        raise ValueError("The charting system must supply finalized, signed billing facts.")
    if not has_final_signature(payload.get("documentation_final")):
        raise ClinicalDocumentationPending("The charting system must supply finalized, signed billing facts.")
    if not _is_versioned_reference(encounter):
        raise ValueError("The charting response needs a versioned encounter reference.")
    if set(payload) - {"result", "encounter", "conditions", "documentation_final"}:
        raise ValueError("The charting adapter must supply only the diagnosis billing subset.")

    subject = response.get("subject") or {}
    subscriber = subject.get("openpractice_patient") or {}
    if subscriber.get("namespace") != "openpractice" or not subscriber.get("value") or not response.get("link_id"):
        raise ValueError("The charting response needs a linked billing subscriber.")

    start = (encounter.get("period") or {}).get("start") or ""
    try:
        service_start = datetime.fromisoformat(start)
    except ValueError:
        raise ValueError("The charting response needs a valid service date.") from None
    if service_start.tzinfo is None:
        raise ValueError("The charting service date needs a time zone.")

    ordered = _ranked_diagnoses(payload.get("conditions") or [], encounter_ref)
    revision = sha256(repr((
        response.get("issuer"), response["link_id"], subscriber["value"],
        encounter_ref, encounter["version"], start, ordered,
    )).encode()).hexdigest()
    return BillingFacts(subscriber["value"], service_start.date(), tuple(row[0] for row in ordered), revision)


def _ranked_diagnoses(conditions, encounter_ref):
    if not isinstance(conditions, list) or not 1 <= len(conditions) <= 12:
        raise ValueError("The charting system must provide one to twelve confirmed diagnoses.")
    ranked = {}
    for condition in conditions:
        if not _is_versioned_reference(condition):
            raise ValueError("Chart diagnoses need a versioned condition reference.")
        rank = condition.get("rank")
        coding = condition.get("code") or {}
        code = coding.get("code") or ""
        if (
            condition.get("encounter_ref") != encounter_ref
            or condition.get("category") != "encounter-diagnosis"
            or not _is_positive_integer(rank)
            or rank in ranked
            or set(coding) != {"system", "code"}
            or coding["system"] != ICD_10_CM
            or not re.fullmatch(r"[A-Z][0-9][A-Z0-9](?:\.?[A-Z0-9]{1,4})?", code)
        ):
            raise ValueError("The charting response needs ranked ICD-10-CM encounter diagnoses.")
        ranked[rank] = (code, condition["id"], condition["version"])
    if set(ranked) != set(range(1, len(conditions) + 1)):
        raise ValueError("Chart diagnosis ranks must start at one and be consecutive.")

    return [ranked[rank] for rank in sorted(ranked)]
