"""Synthetic facility service periods, independent of portal and billing grants.

Only trusted practice adapters may record events or check service for internal
planning. Facility callers use residents and require_resident on every request.
Neither a service period nor a roster grant permits scheduling or payment.
"""

from dataclasses import dataclass
from datetime import datetime, timezone
from threading import Lock
from typing import Callable

from .accounts import Grant, PortalSession, _instant, _references


def _membership(session: PortalSession, selection: str) -> Grant:
    grant = session.require(selection, "roster")
    if grant.kind != "facility" or not grant.site:
        raise PermissionError("A facility site membership is required.")
    return grant


@dataclass(frozen=True, slots=True)
class ServicePeriod:
    practice: str
    organization: str
    site: str
    resident: str
    start: datetime
    end: datetime | None = None

    def __post_init__(self):
        _references(self.practice, self.organization, self.site, self.resident)
        object.__setattr__(self, "start", _instant(self.start))
        if self.end is not None:
            object.__setattr__(self, "end", _instant(self.end))
            if self.end <= self.start:
                raise ValueError("A service period must have positive duration.")

    def ending_at(self, at: datetime) -> "ServicePeriod":
        end = _instant(at)
        if self.end is not None and end > self.end:
            raise ValueError("The new end falls after the approved service period.")
        return ServicePeriod(self.practice, self.organization, self.site, self.resident, self.start, end)

    def contains(self, at: datetime) -> bool:
        return self.start <= at and (self.end is None or at < self.end)

    def overlaps(self, other: "ServicePeriod") -> bool:
        return self.contains(other.start) or other.contains(self.start)


class FacilityRoster:
    """One serving site per resident within each practice at a given instant."""

    def __init__(self, clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc)):
        self._clock = clock
        self._lock = Lock()
        self._periods: dict[tuple[str, str], tuple[ServicePeriod, ...]] = {}
        self._events: dict[tuple[str, str], tuple[ServicePeriod | None, tuple[ServicePeriod, ...]]] = {}

    def admit(self, event_id: str, period: ServicePeriod) -> ServicePeriod:
        self._record(event_id, None, (period,))
        return period

    def transfer(self, event_id: str, period: ServicePeriod, organization: str,
                 site: str, *, at: datetime) -> ServicePeriod:
        """Move the remaining interval without extending a scheduled discharge."""
        if (organization, site) == (period.organization, period.site):
            raise ValueError("A transfer requires a different destination.")
        previous = period.ending_at(at)
        destination = ServicePeriod(period.practice, organization, site, period.resident, at, period.end)
        self._record(event_id, period, (previous, destination))
        return destination

    def discharge(self, event_id: str, period: ServicePeriod, *, at: datetime) -> ServicePeriod:
        closed = period.ending_at(at)
        self._record(event_id, period, (closed,))
        return closed

    def _record(self, event_id: str, source: ServicePeriod | None,
                changes: tuple[ServicePeriod, ...]) -> None:
        _references(event_id)
        practice = changes[0].practice
        event = practice, event_id
        key = practice, changes[0].resident
        with self._lock:
            if event in self._events:
                if self._events[event] != (source, changes):
                    raise ValueError("This service event already has a different decision.")
                return
            periods = self._periods.get(key, ())
            if source is not None and source not in periods:
                raise ValueError("Recheck the service period before updating it.")
            retained = tuple(p for p in periods if p != source)
            if any(p.overlaps(c) for p in retained for c in changes):
                raise ValueError("Conflicting service periods in this practice.")
            self._periods[key] = retained + changes
            self._events[event] = (source, changes)

    def _current(self, practice, organization, site, resident, now) -> ServicePeriod | None:
        return next((p for p in self._periods.get((practice, resident), ())
                     if p.organization == organization and p.site == site and p.contains(now)), None)

    def active_period(self, practice: str, organization: str, site: str, resident: str) -> ServicePeriod | None:
        """Trusted planning snapshot. A caller must separately authorize the site."""
        with self._lock:
            return self._current(practice, organization, site, resident, _instant(self._clock()))

    def active_periods(self, practice: str, organization: str, site: str,
                       residents: tuple[str, ...]) -> dict[str, ServicePeriod | None]:
        """Trusted planning snapshot across one site at a single instant."""
        with self._lock:
            now = _instant(self._clock())
            return {resident: self._current(practice, organization, site, resident, now)
                    for resident in residents}

    def is_current(self, period: ServicePeriod) -> bool:
        """Reject an obsolete snapshot after a transfer or a discharge during lookup."""
        with self._lock:
            return period == self._current(period.practice, period.organization, period.site,
                                           period.resident, _instant(self._clock()))

    def service_start(self, practice: str, organization: str, site: str, resident: str) -> datetime | None:
        """A new admission starts a separate demand period."""
        period = self.active_period(practice, organization, site, resident)
        return period.start if period else None

    def serves(self, practice: str, organization: str, site: str, resident: str) -> bool:
        """Internal service check. Staff authorization is independently required."""
        return self.service_start(practice, organization, site, resident) is not None

    def residents(self, session: PortalSession, selection: str) -> tuple[str, ...]:
        with self._lock:
            grant = _membership(session, selection)
            now = _instant(self._clock())
            return tuple(sorted(resident for practice, resident in self._periods
                                if practice == grant.practice and self._current(
                                    practice, grant.subject, grant.site, resident, now)))

    def require_resident(self, session: PortalSession, selection: str, resident: str,
                         visit_at: datetime | None = None) -> ServicePeriod:
        """A visit must belong to the same service period that is active now."""
        with self._lock:
            grant = _membership(session, selection)
            period = self._current(grant.practice, grant.subject, grant.site, resident,
                                   _instant(self._clock()))
            if period is None or (visit_at is not None and not period.contains(_instant(visit_at))):
                raise PermissionError("Resident unavailable in this context.")
            return period
