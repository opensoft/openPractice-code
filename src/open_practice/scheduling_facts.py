"""Synthetic duration-only input for a scheduling preview.

A trusted adapter resolves the current link independently of the supplied fact.
It owns service-period verification and route approval. No record lookup,
connector, appointment update or export is performed by this module.
"""

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

from .group_scheduling import _references


_SCHEMA = "scheduling-duration/1"


@dataclass(frozen=True, slots=True)
class Source:
    practice: str
    site: str
    patient: str = field(repr=False)
    via: str
    system: str
    recipient: str = "openPractice"
    purpose: str = "scheduling"
    dataset: str = "visit-duration"
    schema: str = _SCHEMA


@dataclass(frozen=True, slots=True)
class Link:
    """Independent snapshot of current service, route and expected source revision."""

    source: Source
    revision: int
    verified: bool = False
    approved: bool = False


@dataclass(frozen=True, slots=True)
class DurationFact:
    source: Source
    revision: int
    observed_at: datetime
    value: int = field(repr=False)
    unit: str = "min"


@dataclass(frozen=True, slots=True)
class Decision:
    minutes: int | None
    status: str
    reasons: tuple[str, ...]
    conflict: bool = False

    @property
    def reason(self) -> str:
        return " ".join(self.reasons)


def _minutes(value: int) -> bool:
    return type(value) is int and 1 <= value <= 1440


def _revision(value: int) -> bool:
    return type(value) is int and value > 0


def _instant(value: datetime) -> datetime | None:
    if not isinstance(value, datetime) or value.utcoffset() is None:
        return None
    try:
        return value.astimezone(timezone.utc)
    except OverflowError:
        return None


def _route(source: Source) -> bool:
    if source.via == "openChart":
        return source.system == "openChart"
    return (source.via == "openHealthHub" and isinstance(source.system, str)
            and bool(source.system) and source.system == source.system.strip())


def _access(source: Source, scope: tuple[str, str, str], link: Link | None) -> str:
    if type(link) is not Link:
        return "No current scheduling route is available."
    if link.verified is not True or (source.practice, source.site, source.patient) != scope:
        return "The current patient and practice link needs verification."
    if link.approved is not True or not _route(source):
        return "The scheduling route is not approved."
    if source.schema != _SCHEMA:
        return "Unsupported scheduling input version."
    if (source.recipient, source.purpose, source.dataset) != ("openPractice", "scheduling", "visit-duration"):
        return "The recipient, purpose or data set is outside scheduling approval."
    if source != link.source or not _revision(link.revision):
        return "The scheduling source does not match the current link."
    return ""


def _issues(fact: DurationFact, revision: int, now: datetime, max_age: timedelta) -> list[str]:
    issues = []
    if not _revision(fact.revision) or fact.revision != revision:
        issues.append("The estimate does not match the current source revision.")
    observed = _instant(fact.observed_at)
    if observed is None or observed > now:
        issues.append("The observation time is missing or invalid.")
    elif now - observed > max_age:
        issues.append("The estimate is stale.")
    if fact.unit != "min" or not _minutes(fact.value):
        issues.append("The estimate must be in positive whole minutes.")
    return issues


def _fallback(override: int | None, reasons: list[str], conflict: bool = False) -> Decision:
    if override is None:
        return Decision(None, "review", tuple(reasons))
    if conflict:
        reasons.append("The estimate conflicts with the provider override.")
    return Decision(override, "override", (*reasons, "Provider override retained."), conflict)


def resolve_duration(
    practice: str, site: str, patient: str, fact: DurationFact | None, *,
    current: Callable[[], Link | None], now: datetime, max_age: timedelta,
    override: int | None = None,
) -> Decision:
    """Use a current approved estimate only when no local provider override exists."""
    scope = practice, site, patient
    _references(*scope)
    instant = _instant(now)
    if instant is None or not isinstance(max_age, timedelta) or max_age <= timedelta(0):
        raise ValueError("Supply an aware clock time and positive freshness limit.")
    if override is not None and not _minutes(override):
        raise ValueError("The provider override must use positive whole minutes.")
    if type(fact) is not DurationFact or type(fact.source) is not Source:
        return _fallback(override, ["No scheduling estimate is available."])
    try:
        link = current()
        issue = _access(fact.source, scope, link)
        if issue:
            return _fallback(override, [issue])
        reasons = _issues(fact, link.revision, instant, max_age)
        latest = current()
        if latest != link or _access(fact.source, scope, latest):
            return _fallback(override, ["Scheduling approval or source changed. Refresh the estimate."])
    except PermissionError:
        return _fallback(override, ["Scheduling input is not authorized."])
    except (TimeoutError, ConnectionError):
        return _fallback(override, ["Scheduling input is unavailable."])
    if reasons or override is not None:
        conflict = fact.unit == "min" and _minutes(fact.value) and fact.value != override
        return _fallback(override, reasons, conflict)
    return Decision(fact.value, "accepted", ("Current scheduling estimate accepted.",))
