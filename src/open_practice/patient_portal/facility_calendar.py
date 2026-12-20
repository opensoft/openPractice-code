"""Read-only synthetic facility calendar. A preview is never an export grant."""

from dataclasses import dataclass
from datetime import datetime
from threading import Lock
from typing import Callable, Iterable
from uuid import uuid4

from .accounts import Grant, PortalAccounts, PortalSession, _instant, _references
from .roster import FacilityRoster, ServicePeriod, _membership


_UNAVAILABLE = "This calendar preview is unavailable. Request another preview."


@dataclass(frozen=True, slots=True)
class CalendarVisit:
    """The scheduling projection is bound to the admission it was booked under."""

    practice: str
    organization: str
    site: str
    resident: str
    service_start: datetime
    provider: str
    start: datetime
    end: datetime

    def __post_init__(self):
        _references(self.practice, self.organization, self.site, self.resident, self.provider)
        object.__setattr__(self, "service_start", _instant(self.service_start))
        object.__setattr__(self, "start", _instant(self.start))
        object.__setattr__(self, "end", _instant(self.end))
        if self.end <= self.start:
            raise ValueError("A calendar visit must have positive duration.")

    def within(self, period: ServicePeriod | None) -> bool:
        return (period is not None and self.service_start == period.start
                and period.contains(self.start) and (period.end is None or self.end <= period.end))


@dataclass(frozen=True, slots=True, repr=False)
class _Preview:
    grant_id: str
    selection: str
    rows: tuple[CalendarVisit, ...]


def _authorize(session: PortalSession, selection: str) -> Grant:
    grant = _membership(session, selection)
    session.require(selection, "schedule")
    return grant


class FacilityCalendar:
    """Read a trusted appointment snapshot only after verifying both operations."""

    def __init__(self, store: PortalAccounts, roster: FacilityRoster,
                 read: Callable[[], Iterable[CalendarVisit]]):
        self._store = store
        self._roster = roster
        self._read = read
        self._lock = Lock()
        self._previews: dict[str, _Preview] = {}

    def _snapshot(self, session: PortalSession, selection: str) -> _Preview:
        if session._store is not self._store:
            raise PermissionError(_UNAVAILABLE)
        grant = _authorize(session, selection)
        scope = grant.practice, grant.subject, grant.site
        candidates = []
        for visit in self._read():
            if type(visit) is not CalendarVisit:
                raise ValueError("Expected a scheduling projection.")
            if (visit.practice, visit.organization, visit.site) == scope:
                candidates.append(visit)
        candidates.sort(key=lambda v: (v.start, v.end, v.resident, v.provider))

        # Finish the potentially lazy read first. Check all admissions at one
        # instant under the roster lock so a transfer cannot split this view.
        with self._roster._lock:
            now = _instant(self._roster._clock())
            rows = tuple(v for v in candidates
                         if v.within(self._roster._current(*scope, v.resident, now)))
            _authorize(session, selection)
            return _Preview(grant.id, selection, rows)

    def entries(self, session: PortalSession, selection: str) -> tuple[CalendarVisit, ...]:
        return self._snapshot(session, selection).rows

    def prepare(self, session: PortalSession, selection: str) -> str:
        preview = self._snapshot(session, selection)
        reference = uuid4().hex
        with self._lock:
            self._previews[reference] = preview
        return reference

    def collect(self, session: PortalSession, selection: str,
                reference: str) -> tuple[CalendarVisit, ...]:
        with self._lock:
            original = self._previews.get(reference)
        if original is None or original.selection != selection:
            raise PermissionError(_UNAVAILABLE)
        current = self._snapshot(session, selection)
        with self._lock:
            if current != original or reference not in self._previews:
                self._previews.pop(reference, None)
                raise PermissionError(_UNAVAILABLE)
        return current.rows
