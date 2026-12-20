"""Recheck synthetic rounds against dated credentials and shared resources.

One practice, site, service and local day per call. The trusted caller supplies
the day's clinician blocks, resident restrictions, and permitted substitutes
for the same roster. Results are proposals. No changes to calendars or pay.
"""

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, replace
from datetime import date

from .parallel_rounds import Assignment, Clinician, Need, Preview, Windows, preview


def _references(*values: str) -> None:
    if any(not isinstance(value, str) or not value or value != value.strip() for value in values):
        raise ValueError("Supply nonempty references without surrounding whitespace.")


def _day(value: date) -> None:
    if type(value) is not date:
        raise ValueError("Supply a local date.")


@dataclass(frozen=True)
class Credential:
    """A service clearance valid from start until, but excluding, expires."""

    practice: str
    site: str
    service: str
    provider: str
    start: date
    expires: date | None = None
    active: bool = True

    def __post_init__(self):
        _references(self.practice, self.site, self.service, self.provider)
        _day(self.start)
        if type(self.active) is not bool:
            raise ValueError("Supply explicit credential status.")
        if self.expires is not None:
            _day(self.expires)
            if self.expires <= self.start:
                raise ValueError("Expiration must follow the start of credential validity.")

    def valid(self, day: date) -> bool:
        return self.active and self.start <= day and (self.expires is None or day < self.expires)


@dataclass(frozen=True)
class Equipment:
    """One confirmed or pending local interval for a physical resource."""

    practice: str
    site: str
    day: date
    resource: str
    start: int
    end: int
    confirmed: bool = True

    def __post_init__(self):
        _references(self.practice, self.site, self.resource)
        _day(self.day)
        if type(self.confirmed) is not bool:
            raise ValueError("Supply explicit confirmation status.")
        if type(self.start) is not int or type(self.end) is not int or not 0 <= self.start < self.end <= 1440:
            raise ValueError("Supply a valid resource interval in minutes.")


@dataclass(frozen=True)
class Assessment:
    prior: Preview | None
    preview: Preview
    affected: tuple[str, ...]
    alternatives: dict[str, tuple[str, ...]]
    unavailable: dict[str, str]


def _calendar(equipment: Iterable[Equipment], practice: str, site: str, day: date) -> dict[str, Windows]:
    spans = {}
    for item in equipment:
        if item.confirmed and (item.practice, item.site, item.day) == (practice, site, day):
            spans.setdefault(item.resource, []).append((item.start, item.end))
    return {resource: tuple(intervals) for resource, intervals in spans.items()}


def _absence(leave: Iterable[tuple[str, date]], day: date) -> set[str]:
    absent = set()
    for provider, when in leave:
        _references(provider)
        _day(when)
        if when == day:
            absent.add(provider)
    return absent


def _roster(clinicians: Iterable[Clinician], credentials: list[Credential], day: date, absent: set[str]):
    allowed = {c.provider for c in credentials if c.valid(day)}
    roster, reasons = [], {}
    for clinician in clinicians:
        provider = clinician.provider
        if not clinician.eligible:
            reasons[provider] = "Roster restriction"
        elif provider not in allowed:
            reasons[provider] = "No active credential for this site and service"
        elif provider in absent:
            reasons[provider] = "On leave"
        elif not clinician.confirmed:
            reasons[provider] = "Availability unconfirmed"
        roster.append(replace(clinician, eligible=clinician.eligible and provider in allowed,
                              confirmed=clinician.confirmed and provider not in absent))
    return roster, reasons


def _permitted(need: Need, old: Assignment, substitutes: Iterable[str]) -> Need:
    if need.resident != old.resident:
        raise ValueError("The prior visit belongs to a different resident.")
    if isinstance(substitutes, str):
        raise ValueError("Supply a collection of permitted alternatives.")
    candidates = (old.provider, *substitutes)
    _references(*candidates)
    allowed = tuple(p for p in dict.fromkeys(candidates) if need.providers is None or p in need.providers)
    return replace(need, providers=allowed)


def _plan(roster, requests, calendar, cap, previous) -> Preview:
    """Use substitutes only if they improve priority-ordered coverage."""
    current = preview(roster, requests, resources=calendar, cap=cap)
    if not any(a.id in previous and a.provider != previous[a.id].provider for a in current.assignments):
        return current
    pinned = [_permitted(n, previous[n.id], ()) if n.id in previous else n for n in requests]
    original = preview(roster, pinned, resources=calendar, cap=cap)
    priority = tuple(n.id in current.pending for n in requests)
    if tuple(n.id in original.pending for n in requests) <= priority:
        return original
    return current


def _compare(prior: Preview | None, current: Preview) -> tuple[str, ...]:
    if prior is None:
        return ()
    now = {a.id: (a.provider, a.start, a.end) for a in current.assignments}
    return tuple(a.id for a in prior.assignments if now.get(a.id) != (a.provider, a.start, a.end))


def assess(practice: str, site: str, day: date, service: str, clinicians: Iterable[Clinician],
           needs: Iterable[Need], credentials: Iterable[Credential], *,
           leave: Iterable[tuple[str, date]] = (), equipment: Iterable[Equipment] = (),
           prior: Preview | None = None, substitutes: Mapping[str, Iterable[str]] | None = None,
           cap: int | None = None) -> Assessment:
    """Keep prior clinicians unless visit-specific alternatives are permitted.

    Alternatives fit the visit in isolation. Only the joint preview accounts
    for competition across all visits. Missing credential or resource evidence
    cannot be supplied by the prior preview.
    """
    _references(practice, site, service)
    _day(day)
    scoped = [c for c in credentials if (c.practice, c.site, c.service) == (practice, site, service)]
    roster, unavailable = _roster(clinicians, scoped, day, _absence(leave, day))
    calendar = _calendar(equipment, practice, site, day)
    previous = {a.id: a for a in prior.assignments} if prior else {}
    permissions = substitutes or {}
    requests = []
    alternatives = {}
    for need in needs:
        if need.id not in previous:
            requests.append(need)
            continue
        old = previous[need.id]
        allowed = _permitted(need, old, permissions.get(need.id, ()))
        alternatives[need.id] = tuple(
            c.provider for c in roster
            if c.provider != old.provider and c.provider in allowed.providers
            and preview((c,), (allowed,), resources=calendar, cap=cap).assignments
        )
        requests.append(allowed)
    current = _plan(roster, requests, calendar, cap, previous)
    return Assessment(prior, current, _compare(prior, current), alternatives, unavailable)
