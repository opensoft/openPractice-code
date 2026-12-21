"""Read-only recurring demand preview for selected residents of one facility.

The host supplies a coherent, site-scoped calendar after existing commitments,
travel and setup. Only resident selections come from the facility. Consume each
provider minute once within the preview. No publication or booking is made.
"""

from dataclasses import dataclass, replace
from datetime import datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

from ..group_scheduling import Need, Segment, _rounds_capacity
from ..recurring_rounds import Pattern, preview_recurring
from .accounts import _instant, _references
from .facility_calendar import _authorize
from .roster import ServicePeriod


@dataclass(frozen=True, repr=False)
class SeriesDemand:
    admission: ServicePeriod
    need: Need
    pattern: Pattern
    prior: tuple[Need, ...] = ()

    def __post_init__(self):
        if self.need.patient != self.admission.resident or self.need.day is not None:
            raise ValueError("Use one undated request per selected admission.")
        if any((v.patient, v.reference) != (self.need.patient, self.need.reference) or v.day is None
               for v in self.prior):
            raise ValueError("Existing dates must belong to the same resident series.")


@dataclass(frozen=True, repr=False)
class Supply:
    practice: str
    organization: str
    site: str
    zone: str
    demand: tuple[SeriesDemand, ...]
    remaining: tuple[Segment, ...]


def _fits(window, minutes, zone, now, admission, expires):
    if not minutes or window.minutes < minutes:
        return False
    start = datetime.combine(window.day, time.min, zone) + timedelta(minutes=window.start)
    end = start + timedelta(minutes=minutes)
    if any(t.replace(fold=0).utcoffset() != t.replace(fold=1).utcoffset() for t in (start, end)):
        return False
    if start.utcoffset() != end.utcoffset():
        return False
    start, end = start.astimezone(timezone.utc), end.astimezone(timezone.utc)
    return (now <= start and admission.contains(start) and (admission.end is None or end <= admission.end)
            and (expires is None or end <= expires))


def _active_on(period, day, zone):
    if day < period.start.astimezone(zone).date():
        return False
    return period.end is None or datetime.combine(day, time.min, zone) < period.end


class RosterSeries:
    def __init__(self, store, roster, *, read, eligible):
        self._store, self._roster = store, roster
        self._read, self._eligible = read, eligible

    def preview(self, session, selection, residents):
        """Return server-side occurrences in the selected order, then date order."""
        if session._store is not self._store:
            raise PermissionError("Select a current facility membership.")
        grant = _authorize(session, selection)
        if type(residents) is not tuple or not residents or len(set(residents)) != len(residents):
            raise ValueError("Choose distinct residents.")
        _references(*residents)
        scope = grant.practice, grant.subject, grant.site
        periods = self._roster.active_periods(*scope, residents)
        if None in periods.values():
            raise PermissionError("Refresh the roster.")
        supply = self._read(grant, tuple(periods.values()))
        if ((supply.practice, supply.organization, supply.site) != scope
                or tuple(d.admission for d in supply.demand) != tuple(periods.values())):
            raise PermissionError("Refresh the current service periods.")
        rows = self._plan(grant, supply)
        if self._roster.active_periods(*scope, residents) != periods or _authorize(session, selection) != grant:
            raise PermissionError("Refresh the roster.")
        return rows

    def _plan(self, grant, supply):
        zone = ZoneInfo(supply.zone)
        now = _instant(self._roster._clock())
        # Check provider overlaps before filtering by resident eligibility.
        windows = {s for s in supply.remaining if s.confirmed or s.mode == "on-demand"}
        _rounds_capacity(tuple(s for s in supply.remaining if s.confirmed))
        results = []
        for demand in supply.demand:
            rows = self._series(grant, demand, windows, zone, now)
            for row in rows:
                if row.status == "available":
                    window = row.segment
                    used = row.need.minutes
                    windows.remove(window)
                    if used < window.minutes:
                        windows.add(replace(window, start=window.start + used, minutes=window.minutes - used))
                results.append(row)
        return tuple(results)

    def _series(self, grant, demand, windows, zone, now):
        def authorized(need):
            return (need.patient == demand.admission.resident and
                    (grant.expires_at is None or datetime.combine(need.day, time.min, zone) < grant.expires_at))

        def available(window):
            return (_fits(window, demand.need.minutes, zone, now, demand.admission, grant.expires_at)
                    and self._eligible(demand, window) is True)

        return preview_recurring(
            demand.need, demand.pattern, (s for s in windows if available(s)), authorize=authorized,
            in_service=lambda need: _active_on(demand.admission, need.day, zone), existing=demand.prior,
        )
