"""Billing readiness and filing clocks. The payer supplies the deadline."""

from datetime import datetime, timezone
from math import ceil
import re

from open_practice.charting import ClinicalDocumentationPending
from open_practice.clinical_handoff import CapabilityUnavailable
from open_practice.mock_openchart import read_mock_billing_facts


def _deadline(value):
    if not isinstance(value, str) or not re.fullmatch(
        r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(Z|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])", value,
    ):
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(timezone.utc)
    except (ValueError, OverflowError):
        return None


def documentation_hold(encounter, deadline, *, now=None):
    """Project only the hold and server-relative filing clock. A timeout cannot clear a hold."""
    try:
        read_mock_billing_facts(encounter)
    except CapabilityUnavailable:
        status = "unsupported"
    except ClinicalDocumentationPending:
        status = "unsigned"
    except (ValueError, OSError):
        status = "unavailable"
    else:
        return None

    return {"status": status, **filing_clock(deadline, now=now)}


def filing_clock(deadline, *, now=None):
    """Report time only. A deadline never establishes a clinical status or authorizes a charge."""
    due = _deadline(deadline)
    remaining = None
    if due is not None:
        remaining = max(0, ceil((due - (now or datetime.now(timezone.utc))).total_seconds()))
    return {
        "deadline_at": due.isoformat().replace("+00:00", "Z") if due else None,
        "remaining_seconds": remaining,
    }
