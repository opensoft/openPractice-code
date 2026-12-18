"""EB-17. Manual billing evidence from a named test biller, never clinical facts."""

from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from hashlib import sha256
import json
import re

from open_practice import mock_openchart
from open_practice.test_subscriber_roster import SUBSCRIBER_REF


MODE = "open_practice_manual_charge_entry"
UNLINKED = "no_linked_ehr"
UNSUPPORTED = "capability_unsupported"
IDENTITY_REVIEW = "identity_review"


@dataclass(frozen=True)
class ManualCharge:
    actor: str
    at: str
    reason: str
    visit: str
    service_date: date
    subscriber_ref: str
    diagnoses: tuple[str, ...]
    digest: str

    def provenance(self):
        return {
            "source": "manual", "actor": self.actor, "entered_at": self.at, "reason": self.reason,
            "visit": self.visit, "entry_sha256": self.digest,
        }


def unlinked(config):
    """The portable test exporter's implicit mock is not a no-EHR deployment."""
    if config.get(MODE) != "unlinked":
        return False
    if (config.get("open_practice_novitas_test") != 1
            or any(key in config for key in ("ehr_exchange", "open_practice_mock_clinical_facts",
                                              "open_practice_mock_inactive_links",
                                              "open_practice_mock_unsigned_encounters"))):
        raise ValueError("The no-EHR setting conflicts with the chart configuration.")
    return True


def _identity(case):
    subscriber, visit = case.get("subscriber_ref"), case.get("manual_visit_ref")
    match = SUBSCRIBER_REF.fullmatch(subscriber) if isinstance(subscriber, str) else None
    if not match or not 1 <= int(match[1]) <= 25:
        raise ValueError("Enter a configured synthetic subscriber reference.")
    if not isinstance(visit, str) or not re.fullmatch(r"[a-zA-Z0-9-]{1,140}", visit):
        raise ValueError("Enter the synthetic visit reference.")
    try:
        day = date.fromisoformat(str(case.get("service_date")))
    except ValueError:
        raise ValueError("Enter the service date.") from None
    if str(day) != str(case.get("service_date")):
        raise ValueError("Enter the service date as YYYY-MM-DD.")
    return subscriber, visit, day


def eligibility(case, config):
    """Run at entry and again at approval. Never infer permission from a missing chart read."""
    subscriber, visit, day = _identity(case)
    if case.get("charge_source") != "Manual" or config.get("open_practice_novitas_test") != 1:
        raise ValueError("Manual entry requires a configured test site.")
    if unlinked(config):
        if case.get("chart_encounter_ref") or visit.startswith("OC-MOCK-"):
            raise ValueError("A superbill on an unlinked site cannot identify a chart encounter.")
        return UNLINKED
    if config.get(MODE) == "linked" and case.get("chart_encounter_ref") == visit:
        if "ehr_exchange" in config:
            from .signed_visits import capability

            _, supported = capability(case.get("source_appointment"), visit, subscriber, day)
            if supported is False:
                return UNSUPPORTED
            raise ValueError("The linked chart now supports billing. Review the signed chart for this visit.")
        try:
            if mock_openchart.unsupported_visit(visit, config) == (subscriber, day):
                return UNSUPPORTED
        except (OSError, ValueError):
            pass
    raise ValueError("Manual entry requires a verified unsupported billing capability for this visit.")


def diagnoses(text):
    if not isinstance(text, str) or not text.isascii() or len(text) > 140:
        raise ValueError("Enter one to twelve ICD-10-CM codes in diagnosis order.")
    result = []
    for value in text.split(","):
        code = value.strip().upper()
        if not re.fullmatch(r"[A-Z][0-9][A-Z0-9](?:\.?[A-Z0-9]{1,4})?", code):
            raise ValueError("Use only comma-separated ICD-10-CM codes.")
        code = code.replace(".", "")
        result.append(code if len(code) == 3 else code[:3] + "." + code[3:])
    if len(result) > 12 or len(result) != len(set(result)):
        raise ValueError("Enter one to twelve distinct diagnoses.")
    return tuple(result)


def _service(line):
    try:
        amount = Decimal(str(line.get("charge")))
        if not amount.is_finite() or not 0 < amount <= Decimal("99999.90") or round(amount, 2) != amount:
            raise ValueError
    except (InvalidOperation, ValueError):
        raise ValueError("A manual service needs a valid amount in cents.") from None
    return [line.get("procedure_code"), format(amount, ".2f"), str(line.get("units")),
            line.get("diagnosis_pointers"), line.get("modifiers") or ""]


def capture(case):
    """Ordinary drafts cannot authorize a charge against a suspended link."""
    return _capture(case, review_digest=None)


def _capture(case, *, review_digest):
    """Bind the exact approved inputs, normalizing Currency and Date round trips through Frappe."""
    subscriber, visit, day = _identity(case)
    actor, at, reason = case.get("manual_actor"), case.get("manual_at"), case.get("manual_reason")
    if review_digest is None:
        eligible = reason in (UNLINKED, UNSUPPORTED)
    else:
        eligible = (reason == IDENTITY_REVIEW and not case.get("chart_encounter_ref")
                    and re.fullmatch(r"[a-f0-9]{64}", review_digest))
    if (not eligible or case.get("charge_source") != "Manual" or case.get("chart_revision")
            or (reason == UNLINKED and case.get("chart_encounter_ref"))
            or (reason == UNSUPPORTED and case.get("chart_encounter_ref") != visit)):
        raise ValueError("Invalid manual charge source.")
    if not isinstance(actor, str) or not actor.strip() or actor in ("Guest", "Administrator"):
        raise ValueError("A named biller must enter the manual charge.")
    if not isinstance(at, str) or datetime.fromisoformat(at).utcoffset() != timedelta(0):
        raise ValueError("A manual charge needs a UTC entry time.")
    if case.get("manual_final") != 1:
        raise ValueError("Confirm final clinician-signed documentation before entering charges.")
    codes = diagnoses(case.get("manual_diagnoses"))
    lines = [_service(line) for line in case.get("charges") or []]
    if not lines or not case.get("name"):
        raise ValueError("A manual charge needs a saved case and service lines.")
    basis = [case["name"], case.get("source_appointment") or "", visit, subscriber, str(day),
             case.get("place_of_service") or "", codes, lines, reason, actor, at]
    if review_digest is not None:
        basis.append(review_digest)
    digest = sha256(json.dumps(basis, separators=(",", ":")).encode()).hexdigest()
    return ManualCharge(actor, at, reason, visit, day, subscriber, codes, digest)


def approved(case):
    """Only the locked submitted case supplies this evidence to the batch release."""
    entry = capture(case)
    if case.get("docstatus") != 1 or entry.digest != case.get("manual_digest"):
        raise ValueError("The manual charge no longer matches its approval.")
    return entry
