"""Read-only recurring demand preview for selected residents of one facility.

The host supplies a coherent, site-scoped calendar after existing commitments,
travel and setup. Only resident selections come from the facility. Consume each
provider minute once within the preview. No publication or booking is made.
"""

from collections import defaultdict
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


def _remaining(windows, now, zone):
    """Trim elapsed time up to the next whole local minute."""
    local = now.astimezone(zone)
    minute = local.hour * 60 + local.minute + int(bool(local.second or local.microsecond))
    by_day = defaultdict(set)
    _rounds_capacity(tuple(s for s in windows if s.confirmed))
    for window in windows:
        if window.day < local.date() or not (window.confirmed or window.mode == "on-demand"):
            continue
        start = max(window.start, minute) if window.day == local.date() else window.start
        left = window.start + window.minutes - start
        if left > 0:
            by_day[window.day].add(replace(window, start=start, minutes=left))
    return by_day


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
        zone = ZoneInfo(supply.zone)
        rows = self._plan(grant, supply, zone)
        if self._roster.active_periods(*scope, residents) != periods or _authorize(session, selection) != grant:
            raise PermissionError("Refresh the roster.")
        now = _instant(self._roster._clock())
        if any(row.segment and not _fits(row.segment, row.need.minutes, zone, now,
                                         periods[row.need.patient], grant.expires_at) for row in rows):
            raise ValueError("An offered time has passed. Refresh the preview.")
        return rows

    def _plan(self, grant, supply, zone):
        now = _instant(self._roster._clock())
        capacity = _remaining(supply.remaining, now, zone)
        due = defaultdict(list)
        results = [[] for _ in supply.demand]
        previous = {}
        for index, demand in enumerate(supply.demand):
            for day in demand.pattern.dates():
                due[day].append(index)

        for day in sorted(due):
            windows = frozenset(capacity[day])
            eligible = {}

            def allowed(index, window):
                if (index, window) not in eligible:
                    request = supply.demand[index]
                    eligible[index, window] = (
                        request.need.provider in (None, window.provider)
                        and _fits(window, request.need.minutes, zone, now, request.admission, grant.expires_at)
                        and self._eligible(request, window) is True
                    )
                return eligible[index, window]

            ranked = sorted(due[day], key=lambda i: len({
                s.provider for s in windows if s.confirmed and allowed(i, s)
            }))
            plans = {windows: (0, ())}
            for index in ranked:
                def options(free):
                    candidates = [s for s in free if allowed(index, s)]
                    return _occurrence(day, supply.demand[index], candidates, previous.get(index), grant, zone)

                plans = _advance(plans, options)
            _, chosen = next(iter(plans.values()))
            for index, row in zip(ranked, chosen):
                if row.status == "available":
                    previous[index] = row.need
                results[index].append(row)
        return tuple(row for series in results for row in series)


def _advance(plans, options):
    """Retain alternative provider assignments so an early tie can be resolved later.

    As in parallel rounds, bound the search. Equal free windows are interchangeable
    for remaining residents. Keep the best result for each distinct remainder.
    """
    expanded = {}

    def retain(free, count, rows):
        if free not in expanded or expanded[free][0] < count:
            expanded[free] = count, rows

    for windows, (count, rows) in plans.items():
        row, fits = options(windows)
        if row.status != "available":
            retain(windows, count, rows + (row,))
            continue
        for window in fits:
            free = windows - {window}
            used = row.need.minutes
            if used < window.minutes:
                free = free | {replace(window, start=window.start + used, minutes=window.minutes - used)}
            retain(free, count + 1, rows + (replace(row, segment=window),))

    best = sorted(expanded, key=lambda free: expanded[free][0], reverse=True)[:128]
    return {free: expanded[free] for free in best}


def _occurrence(day, demand, candidates, previous, grant, zone):
    def authorized(need):
        return (need.patient == demand.admission.resident and
                (grant.expires_at is None or datetime.combine(need.day, time.min, zone) < grant.expires_at))

    pattern = Pattern(day, (day.weekday(),), count=1, min_days=demand.pattern.min_days)
    prior = demand.prior + ((previous,) if previous else ())
    # Prefer an exact fit so a short visit does not split a longer block.
    confirmed = sorted((s for s in candidates if s.confirmed), key=lambda s: (s.minutes, s.start, s.provider))
    if confirmed:
        candidates = confirmed[:1]
    row, = preview_recurring(
        demand.need, pattern, candidates, authorize=authorized,
        in_service=lambda need: _active_on(demand.admission, need.day, zone), existing=prior,
    )
    return row, confirmed
