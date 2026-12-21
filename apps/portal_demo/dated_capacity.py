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


def route_for_day(data, day, visits):
    """Compare candidate groups of up to three stops without duplicating the provider's time."""
    block = data.first
    required = data.baseline[0] if day == WEEK else ()
    prior = tuple(v for v in data.visits if v.site in required)
    if not set(required) <= block.eligible_sites or any(s not in data.overhead for s in required):
        return None
    optional = sorted({v.site for v in visits if v.site in data.overhead and v.site in block.eligible_sites}
                      - set(required))
    plans = []
    for subset in combinations(optional, min(len(optional), 3 - len(required))):
        candidate = replace(block, eligible_sites=frozenset((*required, *subset)))
        result = simulate(candidate, prior + tuple(visits), data.travel, data.overhead, required=required)
        for plan in result.alternatives + (result.best,):
            if plan and all(v.id in plan.scheduled for v in prior):
                plans.append(plan)
    return min(plans, key=lambda p: (len(p.pending), p.drive_minutes, p.overhead_minutes, p.order), default=None)


def _describe(data, day, visits, restricted):
    total = len(visits) + len(restricted)
    label = f"{day:%a %b %d} · {total} requested"
    if day.weekday() != 0:
        return f"{label} · All pending on-demand confirmation."
    plan = route_for_day(data, day, visits)
    if not plan:
        return f"{label} · All pending. Check travel, eligibility, service dates and available minutes."
    fitted = [v.id for v in visits if v.id in plan.scheduled]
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
    restricted = defaultdict(list)
    for site, row, period in rows:
        start = datetime.combine(row.day, time(9), timezone.utc)
        end = start + timedelta(minutes=data.first.minutes)
        if period.end is not None and end > period.end:
            restricted[row.day].append(row.resident)
        else:
            by_day[row.day].append(estimates[site, row.resident])
    days = sorted(set(by_day) | set(restricted))
    lines = [_describe(data, day, by_day[day], restricted[day]) for day in days]
    require(data == planner.snapshot() and rows == queue.review_rows(planner, PRACTICE, ROSTERS))
    return [NOTE, *lines]
