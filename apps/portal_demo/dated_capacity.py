"""Staff-only, read-only projection of pending series against a shared Monday block."""

from collections import defaultdict
from dataclasses import replace
from datetime import datetime, time, timedelta, timezone
from itertools import combinations

from open_practice.rounds_simulator import simulate
from practice import PRACTICE, ROSTERS, SITES, require
from rounds import WEEK


HEADING = "Capacity by requested date"
NOTE = ("Preview only. One 180-minute Monday block covers up to three facilities. "
        "Jan 4 keeps the current Monday workload first. Later Mondays assume an empty block. "
        "Friday needs confirmation. No time is reserved.")


def _late_contact(plan, data, minutes, deadlines):
    """Check the end of each contact, allowing return travel after discharge."""
    origin = data.first.start
    elapsed = 0
    for stop in plan.stops:
        elapsed += data.travel[origin, stop.site] + data.overhead[stop.site]
        for index, ref in enumerate(stop.scheduled):
            if index:
                elapsed += data.first.transition
            elapsed += minutes[ref]
            if ref in deadlines and elapsed > deadlines[ref]:
                return ref
        origin = stop.site
    return None


def _respect_departures(plan, data, requests, deadlines, required):
    # Refit this order after each missed cutoff. The released time can fit a later visit.
    minutes = {v.id: v.minutes for v in requests}
    while late := _late_contact(plan, data, minutes, deadlines):
        requests = tuple(replace(v, minutes=None) if v.id == late else v for v in requests)
        block = replace(data.first, eligible_sites=frozenset(plan.order))
        plan = simulate(block, requests, data.travel, data.overhead,
                        required=plan.order, baseline=plan.order).baseline
        if any(not stop.scheduled and stop.site not in required for stop in plan.stops):
            return None
    return plan


def route_for_day(data, day, visits, deadlines=None):
    """Compare candidate groups of up to three stops without duplicating the provider's time."""
    block = data.first
    required = data.baseline[0] if day == WEEK else ()
    prior = tuple(v for v in data.visits if v.site in required)
    if not set(required) <= block.eligible_sites or any(s not in data.overhead for s in required):
        return None
    optional = sorted({v.site for v in visits if v.site in data.overhead and v.site in block.eligible_sites}
                      - set(required))
    deadlines = deadlines or {}

    # This capacity comparison protects prior work and earlier cutoffs. For equal
    # deadlines, compare shorter contacts first so roster order cannot lower the count.
    def priority(visit):
        minutes = visit.minutes if visit.minutes is not None else block.minutes + 1
        return deadlines.get(visit.id, block.minutes), minutes, visit.id

    requests = prior + tuple(sorted(visits, key=priority))
    plans = []
    for subset in combinations(optional, min(len(optional), 3 - len(required))):
        candidate = replace(block, eligible_sites=frozenset((*required, *subset)))
        result = simulate(candidate, requests, data.travel, data.overhead, required=required)
        for plan in result.alternatives + (result.best,):
            if plan and deadlines:
                plan = _respect_departures(plan, data, requests, deadlines, required)
            if plan and all(v.id in plan.scheduled for v in prior):
                plans.append(plan)
    return min(plans, key=lambda p: (len(p.pending), p.drive_minutes, p.overhead_minutes, p.order), default=None)


def _describe(data, day, visits, deadlines):
    total = len(visits)
    label = f"{day:%a %b %d} · {total} requested"
    if day.weekday() != 0:
        return f"{label} · All pending on-demand confirmation."
    plan = route_for_day(data, day, visits, deadlines)
    if not plan:
        return f"{label} · All pending. Check travel, eligibility, service dates and available minutes."
    requested = {v.id for v in visits}
    fitted = [ref for ref in plan.scheduled if ref in requested]
    restricted = [ref for ref in deadlines if ref not in fitted]
    route = " → ".join(SITES[stop.site] for stop in plan.stops)
    summary = (f"{label} · {len(fitted)} fit · {total - len(fitted)} pending. {route}. "
               f"{plan.patient_minutes} patient minutes, {plan.drive_minutes} driving, "
               f"{plan.overhead_minutes} setup and transitions, {plan.buffer_minutes} buffer, "
               f"{plan.remaining_minutes} free.")
    if fitted:
        summary += " Dated visits that fit · " + ", ".join(fitted) + "."
    if restricted:
        summary += " Check service dates · " + ", ".join(restricted) + "."
    return summary


def capacity_lines(planner, data):
    queue = planner.practice.requests
    rows = queue.review_rows(planner, PRACTICE, ROSTERS)
    if not rows:
        return []
    # Reapply reviewed contact durations without overwriting the minutes submitted by the facility.
    estimates = {}
    for site in {s for s, _, _ in rows}:
        residents = sorted({row.resident for s, row, _ in rows if s == site})
        for visit in planner.practice.forecast(site, residents):
            estimates[site, visit.id] = visit
    by_day = defaultdict(list)
    deadlines = defaultdict(dict)
    for site, row, period in rows:
        start = datetime.combine(row.day, time(9), timezone.utc)
        end = start + timedelta(minutes=data.first.minutes)
        if period.end is not None and end > period.end:
            deadlines[row.day][row.resident] = (period.end - start) // timedelta(minutes=1)
        by_day[row.day].append(estimates[site, row.resident])
    lines = [_describe(data, day, by_day[day], deadlines[day]) for day in sorted(by_day)]
    require(data == planner.snapshot() and rows == queue.review_rows(planner, PRACTICE, ROSTERS))
    return [NOTE, *lines]
