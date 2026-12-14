"""Map approved billing cases to a Colorado Medicare Part B 837P."""

import re
from datetime import date
from hashlib import sha256
from decimal import Decimal, InvalidOperation

from claimlab import x837p
from open_practice import manual_charge
from open_practice.mock_openchart import FLU_ENCOUNTER_PREFIX, read_mock_billing_facts
from open_practice.registry.patients import parse_identity
from open_practice.test_subscriber_roster import get_test_subscriber


PAYER_ID = "04112"
CHART_SOURCES = (None, "", "Chart")
_BILLING_BOX_ADDRESS = re.compile(r"(?:P\.? *O\.? *BOX|POST[ -]+OFFICE +BOX|LOCK[ -]*(?:BOX|BIN))\b")


def _field(values, key, pattern=r"[ -~]+", limit=60):
    value = str(values.get(key) or "").strip().upper()
    if len(value) > limit or re.fullmatch(pattern, value) is None or any(c in value for c in "*:~^"):
        raise ValueError(f"Invalid or missing {key.replace('_', ' ')}.")
    return value


def _date(values, key):
    try:
        return date.fromisoformat(str(values.get(key)))
    except ValueError:
        raise ValueError(f"Invalid or missing {key.replace('_', ' ')}.") from None


def _address(values):
    return {
        "address": _field(values, "address"),
        "city": _field(values, "city", limit=30),
        "state": _field(values, "state", r"[A-Z]{2}"),
        "zip": _field(values, "postal_code", r"[0-9]{5}(?:[0-9]{4})?"),
    }


def _npi(values, key):
    npi = _field(values, key, r"[0-9]{10}")
    digits = [int(digit) for digit in npi]
    # The CMS check digit includes the 80840 prefix, which adds 24 to the Luhn total.
    total = 24 + sum(digits[1::2]) + sum(2 * digit - (9 if digit > 4 else 0) for digit in digits[::2])
    if total % 10:
        role = key.removesuffix("_npi").replace("_", " ")
        raise ValueError(f"The {role} NPI has an invalid check digit.")
    return npi


def _service_facility(case):
    fields = ("name", "address", "address_2", "city", "state", "postal_code", "npi")
    if not any(str(case.get(f"service_facility_{field}") or "").strip() for field in fields):
        return None

    address = _field(case, "service_facility_address", limit=55)
    if re.match(r"(?:P\.?\s*O\.?|POST OFFICE)\s*BOX\b", address):
        raise ValueError("Enter the service facility's physical street address.")
    facility = {
        "name": _field(case, "service_facility_name"),
        "address": address,
        "city": _field(case, "service_facility_city", limit=30),
        "state": _field(case, "service_facility_state", r"[A-Z]{2}"),
        "zip": _field(case, "service_facility_postal_code", r"[0-9]{5}-?[0-9]{4}").replace("-", ""),
    }
    if str(case.get("service_facility_address_2") or "").strip():
        facility["address_2"] = _field(case, "service_facility_address_2", limit=55)
    if str(case.get("service_facility_npi") or "").strip():
        facility["npi"] = _npi(case, "service_facility_npi")
    return facility


def _charge(line, service_date, diagnosis_count):
    try:
        charge = Decimal(str(line.get("charge")))
    except InvalidOperation:
        raise ValueError("A service line needs a valid charge.") from None
    if not charge.is_finite() or not 0 < charge <= Decimal("99999.90") or charge != round(charge, 2):
        raise ValueError("Service line charges must be positive amounts in cents within Medicare's limit.")
    units = str(line.get("units") or "")
    if not re.fullmatch(r"[1-9][0-9]{0,3}", units):
        raise ValueError("Service line units must be a positive whole number.")
    pointers = str(line.get("diagnosis_pointers") or "")
    if not re.fullmatch(r"[1-9][0-9]?(?: *, *[1-9][0-9]?){0,3}", pointers):
        raise ValueError("Enter one to four comma-separated diagnosis pointers for each line.")
    pointers = [int(pointer) for pointer in pointers.split(",")]
    if max(pointers) > diagnosis_count or len(pointers) != len(set(pointers)):
        raise ValueError("Service line diagnosis pointers must identify distinct diagnoses on this case.")
    modifiers = [part.strip().upper() for part in (line.get("modifiers") or "").split(",") if part.strip()]
    if len(modifiers) > 4 or any(re.fullmatch(r"[A-Z0-9]{2}", part) is None for part in modifiers):
        raise ValueError("A service line supports up to four two-character modifiers.")
    return {
        "cpt": _field(line, "procedure_code", r"[A-Z0-9]{5}"),
        "charge": charge,
        "units": units,
        "date": service_date.strftime("%Y%m%d"),
        "dx_pointers": pointers,
        "modifiers": modifiers,
    }


def _payer_sex(subscriber, registry_identity):
    roster_sex = _field(subscriber, "administrative_sex", r"[FM]")
    if registry_identity is None:
        return roster_sex
    sex = {"female": "F", "male": "M"}.get(registry_identity["administrative_sex"])
    if sex != roster_sex:
        raise ValueError("The registry administrative sex must match the approved synthetic roster.")
    name = {"given": [_field(subscriber, "patient_first_name", limit=35)],
            "family": _field(subscriber, "patient_last_name")}
    identity = parse_identity(name, subscriber["date_of_birth"])
    if (identity["match_key"], identity["birth_date"]) != (
        registry_identity["legal_name_key"], registry_identity["birth_date"],
    ):
        raise ValueError("The registry legal name and birth date must match the approved synthetic roster.")
    return sex


def registry_coverage_version(case, identity):
    if not identity or "coverage_versions" not in identity:
        return None
    version = identity["coverage_versions"].get(str(case.get("service_date")))
    if not isinstance(version, str) or not re.fullmatch(r"[a-f0-9]{32}", version):
        raise ValueError("The service date needs a current registry coverage version.")
    return version


def coverage_digest(version):
    return sha256(version.encode("ascii")).hexdigest() if version else None


def billing_facts(encounter_ref):
    """An installed site's configured exchange always wins, even on failure."""
    try:
        import frappe
    except ModuleNotFoundError as exc:
        if exc.name != "frappe":
            raise
    else:
        if "ehr_exchange" in getattr(frappe, "conf", {}):
            from .ehr_site import read_facts
            return read_facts(encounter_ref)
        if (getattr(getattr(frappe, "local", None), "site", None)
                and frappe.conf.get("open_practice_novitas_test") != 1):
            raise ValueError("No authorized clinical facts source.")
    return read_mock_billing_facts(encounter_ref)


def case_to_claim(case, *, today, roster=None, registry_identity=None, manual_entry=None):
    if not case.get("coverage_verified"):
        raise ValueError("Verify primary Medicare Part B coverage for the date of service.")
    encounter_ref = case.get("chart_encounter_ref")
    is_manual = case.get("charge_source") == "Manual"
    if is_manual:
        if not isinstance(manual_entry, manual_charge.ManualCharge) or manual_charge.approved(case) != manual_entry:
            raise ValueError("A manual case requires its approved staff entry.")
        facts = manual_entry
    else:
        if manual_entry is not None or case.get("charge_source") not in CHART_SOURCES or case.get("manual_digest"):
            raise ValueError("The case does not match its charge source.")
        facts = billing_facts(encounter_ref)
        if (case.get("subscriber_ref"), case.get("chart_revision")) != (facts.subscriber_ref, facts.revision):
            raise ValueError("The charting handoff changed. Review the latest facts before release.")
    return _claim_from_facts(case, facts, today=today, roster=roster, registry_identity=registry_identity)


def _claim_from_facts(case, facts, *, today, roster, registry_identity):
    """Apply service, date and route checks after coverage and source admission."""
    encounter_ref = case.get("chart_encounter_ref")
    is_manual = isinstance(facts, manual_charge.ManualCharge)
    subscriber = roster.get_subscriber(facts.subscriber_ref) if roster else get_test_subscriber(facts.subscriber_ref)
    service_date = facts.service_date
    if registry_identity and "service_date" in case and str(case["service_date"]) != str(service_date):
        raise ValueError("The coverage version must match the chart service date.")
    birth_date = _date(subscriber, "date_of_birth")
    if not birth_date <= service_date <= today:
        raise ValueError("Service date must fall between the patient's date of birth and today.")
    diagnoses = list(facts.diagnoses)
    lines = [_charge(line, service_date, len(diagnoses)) for line in case.get("charges") or []]
    if not lines:
        raise ValueError("At least one service line is required.")
    if sum(line["charge"] for line in lines) > Decimal("99999.90"):
        raise ValueError("Total claim charges exceed Medicare's limit.")

    pos = case.get("place_of_service") or ""
    # A signed chart can have an opaque encounter ID. Apply the same rehearsal
    # checks to an administration-only charge without relying on a mock prefix.
    flu = (
        all(line["cpt"] == "G0008" for line in lines)
        or (encounter_ref or "").startswith(FLU_ENCOUNTER_PREFIX)
        or bool(registry_identity and case.get("source_appointment"))
    )
    if is_manual:
        flu = flu or bool(case.get("source_appointment")) or pos in ("01", "60") or any(
            line["cpt"] == "G0008" for line in lines
        )
    if flu:
        if pos not in ("01", "60"):
            raise ValueError("Select place of service 01 or 60 for the flu administration test.")
        if diagnoses != ["Z23"] or [(line["cpt"], line["units"]) for line in lines] != [("G0008", "1")]:
            raise ValueError("The flu administration test needs a single G0008 line with one unit linked to Z23.")
    elif pos not in ("", "11"):
        raise ValueError("Use place of service 11 for the mock office encounter.")

    if not is_manual and facts.procedures and tuple((line["cpt"], int(line["units"])) for line in lines) != facts.procedures:
        raise ValueError("Review service lines against the charted procedures.")

    claim = {"id": _field(case, "name", r"[A-Z0-9-]{1,17}"), "pos": pos or "11", "diagnoses": diagnoses, "lines": lines}
    if facility := _service_facility(case):
        claim["service_facility"] = facility
    return {
        "patient": {
            "first": _field(subscriber, "patient_first_name", limit=35),
            "last": _field(subscriber, "patient_last_name"),
            "member_id": _field(subscriber, "member_id", r"[A-Z0-9]{11}"),
            "dob": birth_date.strftime("%Y%m%d"),
            "sex": _payer_sex(subscriber, registry_identity),
            **_address(subscriber),
        },
        "payer": {"name": "MEDICARE PART B", "id": PAYER_ID, "filing": "MB"},
        "claim": claim,
    }


def build_test_batch(settings, cases, *, control_number, now, roster=None, registry_identities=None):
    data = prepare_test_batch(
        settings, cases, control_number=control_number, now=now, roster=roster,
        registry_identities=registry_identities,
    )
    payload = "".join(x837p.build_segments(data, ctrl=control_number, test=True, now=now)).encode("ascii")
    validate_test_batch(payload)
    return payload


def _validate_control(control_number):
    if type(control_number) is not int or not 1 <= control_number <= 999_999_999:
        raise ValueError("Interchange control number must be between 1 and 999999999.")


def prepare_test_batch(settings, cases, *, control_number, now, roster=None, registry_identities=None,
                       manual_entries=None):
    """Export original test claims for one Colorado billing provider."""
    _validate_control(control_number)
    if not cases:
        raise ValueError("Select at least one approved billing case.")
    roster_digest = roster.sha256 if roster else None
    if any((case.get("synthetic_roster_sha256") or None) != roster_digest for case in cases):
        raise ValueError("The selected cases must be approved against the current synthetic test roster.")
    registry_identities = registry_identities or {}
    manual_entries = manual_entries or {}
    if set(manual_entries) != {case["name"] for case in cases if case.get("charge_source") == "Manual"}:
        raise ValueError("Every manual charge needs its own approved entry.")
    claims = []
    for case in cases:
        identity = registry_identities.get(case.get("subscriber_ref"))
        if (case.get("registry_binding_sha256") or None) != (identity["binding_sha256"] if identity else None):
            raise ValueError("The selected case must be approved against the current registry binding.")
        version = registry_coverage_version(case, identity)
        if (case.get("registry_coverage_sha256") or None) != coverage_digest(version):
            raise ValueError("The selected case needs approval against the current registry coverage version.")
        claims.append(case_to_claim(case, today=now.date(), roster=roster, registry_identity=identity,
                                    manual_entry=manual_entries.get(case.get("name"))))
    if len({row["claim"]["id"] for row in claims}) != len(claims):
        raise ValueError("Each billing case may appear once in a claim batch.")

    return _test_envelope(settings, claims, control_number)


def _test_envelope(settings, claims, control_number):
    """Assemble the validated claims and control into a Colorado test batch."""
    entity = _field(settings, "provider_type", r"INDIVIDUAL|ORGANIZATION")
    tax_type = _field(settings, "tax_qualifier", r"EI|SY")
    if entity == "ORGANIZATION" and tax_type != "EI":
        raise ValueError("An organization must use an EIN.")
    address = _address(settings)
    if _BILLING_BOX_ADDRESS.match(address["address"]):
        raise ValueError("Enter the billing provider's physical street address.")
    if address["state"] != "CO" or len(address["zip"]) != 9:
        raise ValueError("Enter the Colorado billing provider address with its nine-digit ZIP code.")
    billing = {
        **address,
        "name": _field(settings, "provider_name"),
        "entity_type": "1" if entity == "INDIVIDUAL" else "2",
        "npi": _npi(settings, "billing_npi"),
        "tax_id": _field(settings, "tax_id", r"[0-9]{9}"),
        "tax_qualifier": tax_type,
    }
    if entity == "INDIVIDUAL":
        billing["first"] = _field(settings, "provider_first_name", limit=35)
    if settings.get("billing_taxonomy"):
        billing["taxonomy"] = _field(settings, "billing_taxonomy", r"[A-Z0-9]{10}")
    if entity == "ORGANIZATION":
        rendering = {
            "first": _field(settings, "rendering_first_name", limit=35),
            "last": _field(settings, "rendering_last_name"),
            "npi": _npi(settings, "rendering_npi"),
        }
        if settings.get("rendering_taxonomy"):
            rendering["taxonomy"] = _field(settings, "rendering_taxonomy", r"[A-Z0-9]{10}")
        for row in claims:
            row["claim"]["rendering_provider"] = rendering

    return {
        "submitter": {
            "id": _field(settings, "submitter_id", r"[A-Z0-9]{1,15}"),
            "name": _field(settings, "submitter_name"),
            "contact": _field(settings, "contact_name"),
            "phone": _field(settings, "contact_phone", r"[0-9]{10}"),
        },
        "receiver": {"name": "NOVITAS SOLUTIONS", "id": PAYER_ID, "qualifier": "27"},
        "billing_provider": billing,
        "batch_ref": f"OPB-{control_number:09d}",
        "request_interchange_ack": True,
        "claims": claims,
    }


def validate_test_batch(payload):
    errors = x837p.validate(payload.decode("ascii"), novitas=True)
    if errors:
        raise ValueError("837P validation failed. " + " ".join(errors))
