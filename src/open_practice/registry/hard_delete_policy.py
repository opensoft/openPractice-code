"""Fail-closed lifetime evidence checks before confirming hard-delete eligibility."""

from dataclasses import dataclass
from datetime import datetime
import json


LIFETIME_SOURCES = frozenset({
    "appointment", "thread", "charge", "claim", "statement", "payment", "credit", "refund",
    "eligibility_check", "coverage_use", "ehr_active_link", "ehr_historical_link",
    "accounting_customer", "accounting_posting", "legal_hold", "audit_hold",
})
EVIDENCE_STATES = {"absent", "present", "unknown"}


@dataclass(frozen=True)
class Assessment:
    blocker: str | None
    linked: tuple[str, ...] = ()
    basis: tuple[str, str, str] | None = None


def _unique_object(pairs):
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("Lifetime evidence has repeated source names.")
    return fields


def assess(local, payload, *, valid_until, now, source_ref, revision):
    """Require authoritative absence for every lifetime source and current local state."""
    if local:
        return Assessment("linked_activity", tuple(sorted(local)))
    if not source_ref or not revision or not isinstance(valid_until, datetime):
        return Assessment("dependency_unavailable")
    try:
        if valid_until <= now:
            return Assessment("dependency_unavailable")
        activity = json.loads(payload, object_pairs_hook=_unique_object)
        if (not isinstance(activity, dict) or activity.keys() != LIFETIME_SOURCES
                or any(not isinstance(state, str) or state not in EVIDENCE_STATES for state in activity.values())):
            return Assessment("dependency_unavailable")
    except (TypeError, ValueError):
        return Assessment("dependency_unavailable")
    linked = tuple(sorted(kind for kind, state in activity.items() if state == "present"))
    if linked:
        return Assessment("linked_activity", linked)
    if "unknown" in activity.values():
        return Assessment("dependency_unavailable")
    return Assessment(None, basis=(source_ref, revision, valid_until.isoformat()))


def confirmation_blocker(current, reviewed_basis):
    if current.blocker:
        return current.blocker
    if current.basis != reviewed_basis:
        return "stale_revision"
    return None
