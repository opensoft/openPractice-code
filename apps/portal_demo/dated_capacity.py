"""Staff projections of dated requests and explicit confirmation of Friday coverage."""

from collections import defaultdict
from dataclasses import dataclass, replace
from datetime import datetime, time, timedelta, timezone
from itertools import combinations, permutations, product
from typing import NamedTuple

from friday import OPTIONS, record_shift, shifts, verify_coverage
from origins import dated_option, home_allowed, stop_times
from open_practice.rounds_simulator import simulate
from practice import PRACTICE, ROSTERS, SITES, require
from rounds import WEEK
from staffing import SECOND, available_sites


HEADING = "Capacity by requested date"
NOTE = ("Preview only. Monday allows 180 minutes and Wednesday 120, each with up to three stops. "
        "Jan 4 and Jan 6 keep their own existing work first. Later dates assume empty blocks. "
        "The overflow comparison assumes a second shift of the same length from the office, "
        "the same travel and visit estimates, and no shared equipment or room constraints. "
        "Friday needs confirmation. Estimated routes start at 09:00 UTC. Stop times include existing visits, "
        "setup and transitions. Finish includes the final drive and excludes the reserved buffer. "
        "No time is reserved.")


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


def _shift(data, day):
    if day.weekday() == 2:
        return replace(data, first=data.second, baseline=(data.baseline[1], ()), protected=())
    return data


def route_for_day(data, day, visits, deadlines=None):
    return _fit_route(_shift(data, day), day, visits, deadlines)


def _fit_route(data, day, visits, deadlines=None, *, keep=frozenset(), keep_first=False, preferred=frozenset()):
    """Compare candidate groups of up to three stops without duplicating the provider's time."""
    block = data.first
    required = data.baseline[0] if day in (WEEK, WEEK + timedelta(days=2)) else ()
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
        protected = keep if keep_first else preferred
        return visit.id not in protected, deadlines.get(visit.id, block.minutes), minutes, visit.id

    requests = prior + tuple(sorted(visits, key=priority))
    plans = []
    for subset in combinations(optional, min(len(optional), 3 - len(required))):
        candidate = replace(block, eligible_sites=frozenset((*required, *subset)))
        result = simulate(candidate, requests, data.travel, data.overhead, required=required)
        for plan in result.alternatives + (result.best,):
            if plan and deadlines:
                plan = _respect_departures(plan, data, requests, deadlines, required)
            if plan and keep.issubset(plan.scheduled) and all(v.id in plan.scheduled for v in prior):
                plans.append(plan)
    return min(plans, default=None, key=lambda p: (
        len(preferred.difference(p.scheduled)), len(p.pending), p.drive_minutes, p.overhead_minutes, p.order))


def overflow_route(data, day, visits, primary, deadlines):
    """Keep the first route fixed and use an independent block for unscheduled visits."""
    if day.weekday() not in (0, 2):
        return None
    remaining = [v for v in visits if not primary or v.id not in primary.scheduled]
    if not remaining:
        return None
    data = _shift(data, day)
    sites = available_sites(SECOND, day)
    block = replace(data.first, provider=SECOND, eligible_sites=sites, start="office", end="office")
    other = replace(data, first=block, baseline=((), data.baseline[1]), visits=(), protected=())
    return _fit_route(other, day, remaining, deadlines)


def _driving(pair):
    return sum(plan.drive_minutes for plan in pair)


def _shorter_for_same_visits(baseline, candidate):
    if not baseline or _driving(candidate) >= _driving(baseline):
        return False
    return {ref for route in baseline for ref in route.scheduled} == {
        ref for route in candidate for ref in route.scheduled
    }


def better_split(data, day, visits, deadlines, covered, *, baseline=None):
    """Prefer more visits, then less driving for exactly the same visits."""
    if day.weekday() not in (0, 2) or (covered >= len(visits) and not baseline):
        return None
    data = _shift(data, day)
    sites = sorted({v.site for v in visits} & data.first.eligible_sites)
    required = set(data.baseline[0]) if day in (WEEK, WEEK + timedelta(days=2)) else set()
    candidates = []
    for size in range(1, min(3, len(sites)) + 1):
        for group in combinations(sites, size):
            if len(required.union(group)) > 3:
                continue
            first = _fit_route(data, day, [v for v in visits if v.site in group], deadlines)
            if not first:
                continue
            second = overflow_route(data, day, visits, first, deadlines)
            if not second:
                continue
            scheduled = set(first.scheduled).union(second.scheduled)
            count = sum(v.id in scheduled for v in visits)
            if count > covered or (count == covered and _shorter_for_same_visits(baseline, (first, second))):
                candidates.append((count, first, second))

    def rank(item):
        count, first, second = item
        return -count, first.drive_minutes + second.drive_minutes, first.order, second.order

    return min(candidates, key=rank, default=None)


def _flexible_summary(data, day, visits, deadlines, covered, *, baseline=None):
    comparison = better_split(data, day, visits, deadlines, covered, baseline=baseline)
    if not comparison:
        return ""
    count, first, second = comparison
    lines = [f"If routes can change · {count} of {len(visits)} dated visits fit."]
    if count == covered:
        before, after = _driving(baseline), _driving((first, second))
        lines.append(f"Same visits · {before - after} minutes less driving across both routes ({before} to {after}).")
    requested = {v.id for v in visits}
    for name, plan in ((data.first.provider, first), (SECOND, second)):
        stops = " → ".join(SITES[s] for s in plan.order)
        refs = ", ".join(r for r in plan.scheduled if r in requested) or "existing work only"
        lines.append(f"{name} · {stops} · {refs} · {plan.drive_minutes} driving, {plan.remaining_minutes} free."
                     + stop_times(plan, data.travel))
    pending = sorted(requested.difference(first.scheduled, second.scheduled))
    if pending:
        lines.append("Remaining after this split · " + ", ".join(pending) + ".")
    return " " + " ".join(lines)


def _overflow_summary(data, day, visits, primary, deadlines):
    remaining = [v.id for v in visits if not primary or v.id not in primary.scheduled]
    if not remaining:
        return " No second shift needed for these requests."
    extra = overflow_route(data, day, visits, primary, deadlines)
    if not extra:
        return (f" No additional visits fit with {SECOND}. Check eligibility, service dates and travel. "
                f"Still pending · {', '.join(remaining)}."
                + _flexible_summary(data, day, visits, deadlines, len(visits) - len(remaining)))
    stops = " → ".join(SITES[stop.site] for stop in extra.stops)
    pending = [ref for ref in remaining if ref not in extra.scheduled]
    text = (f" {SECOND} could cover {len(extra.scheduled)} more · {stops} · {', '.join(extra.scheduled)}. "
            f"Second shift · {extra.patient_minutes} patient minutes, {extra.drive_minutes} driving, "
            f"{extra.overhead_minutes} setup and transitions, {extra.buffer_minutes} buffer, "
            f"{extra.remaining_minutes} free." + stop_times(extra, data.travel))
    if pending:
        text += " Still pending · " + ", ".join(pending) + "."
    else:
        text += " All dated requests would fit."
    baseline = (primary, extra) if primary else None
    return text + _flexible_summary(data, day, visits, deadlines, len(visits) - len(pending), baseline=baseline)


def _travel_option(data, day, visits, deadlines, plan):
    option = dated_option(_shift(data, day), plan,
                          lambda shifted: _fit_route(shifted, day, visits, deadlines))
    if not option:
        return ""
    start, end, candidate, timing = option
    stops = " → ".join(SITES[s] for s in candidate.order)
    fitted = sum(visit.id in candidate.scheduled for visit in visits)
    if not fitted:
        return ""
    return (f" Separate one-clinician option for {data.first.provider} · Start from {start} · Finish at {end} · "
            f"{stops} · {fitted} of {len(visits)} dated visits fit · "
            f"{candidate.drive_minutes} min driving · {candidate.remaining_minutes} min free.{timing}")


def wednesday_option(data, monday, remaining, booked, departures):
    """Compare one later office shift without displacing any Wednesday requests."""
    day = monday + timedelta(days=2)
    start = datetime.combine(day, time(9), timezone.utc)
    keep = {v.id for v in booked}
    eligible = data.second.eligible_sites & available_sites(data.second.provider, day)
    extra = [v for v in remaining if v.id not in keep and v.site in eligible
             and (departures[v.id] is None or departures[v.id] > start)]
    if not extra or any(v.site not in eligible for v in booked):
        return ""
    limits = {v.id: (departures[v.id] - start) // timedelta(minutes=1)
              for v in [*booked, *extra] if departures[v.id] is not None
              and departures[v.id] < start + timedelta(minutes=data.second.minutes)}
    # Protect Wednesday before ranking. Also try deadline order when a new contact
    # must finish early, retaining only routes that still include all existing work.
    orders = (True, False) if limits and keep else (True,)
    options = (_fit_route(_shift(data, day), day, [*booked, *extra], limits, keep=keep, keep_first=first)
               for first in orders)
    plan = min((p for p in options if p), default=None,
               key=lambda p: (len(p.pending), p.drive_minutes, p.overhead_minutes, p.order))
    if not plan:
        return ""
    candidates = {v.id for v in extra}
    gained = [ref for ref in plan.scheduled if ref in candidates]
    if not gained:
        return ""
    return (f" Separate office option · Move from Monday to {day:%a %b %d} for review · {', '.join(gained)}. "
            f"Wednesday keeps all {len(keep)} dated requests. {plan.drive_minutes} min driving · "
            f"{plan.remaining_minutes} min free. No requests changed." + stop_times(plan, data.travel))


def _describe(data, day, visits, deadlines, plan, *, compare_home=False):
    total = len(visits)
    label = f"{day:%a %b %d} · {total} requested"
    if day.weekday() == 2:
        label += f" · {data.second.minutes}-minute block"
    elif day.weekday() != 0:
        return f"{label} · All pending on-demand confirmation."
    comparison = _travel_option(data, day, visits, deadlines, plan) if compare_home else ""
    if not plan:
        warning = (f"{label} · No feasible primary route from the office. Check travel and service dates. "
                   "The second shift covers dated requests only.")
        return warning + _overflow_summary(data, day, visits, None, deadlines) + comparison
    requested = {v.id for v in visits}
    fitted = [ref for ref in plan.scheduled if ref in requested]
    restricted = [ref for ref in deadlines if ref not in fitted]
    route = " → ".join(SITES[stop.site] for stop in plan.stops)
    summary = (f"{label} · {len(fitted)} fit · {total - len(fitted)} pending. {route}. "
               f"{plan.patient_minutes} patient minutes, {plan.drive_minutes} driving, "
               f"{plan.overhead_minutes} setup and transitions, {plan.buffer_minutes} buffer, "
               f"{plan.remaining_minutes} free." + stop_times(plan, data.travel))
    if fitted:
        summary += " Dated visits that fit · " + ", ".join(fitted) + "."
    if restricted:
        summary += " Check service dates · " + ", ".join(restricted) + "."
    return summary + _overflow_summary(data, day, visits, plan, deadlines) + comparison


def _friday_inputs(data, shift, deadlines):
    sites = available_sites(shift.provider, shift.day)
    if shift.provider == data.first.provider:
        sites &= data.first.eligible_sites
    block = replace(data.first, provider=shift.provider, minutes=shift.minutes,
                    start="office", end="office", eligible_sites=sites)
    cutoffs = {ref: limit for ref, limit in deadlines.items() if limit < block.minutes}
    return replace(data, first=block), cutoffs


class FridayPlan(NamedTuple):
    pending: frozenset[str]
    driving: int
    detail: str

    @property
    def rank(self):
        return len(self.pending), self.driving

    def describe(self, day, total, label):
        count = len(self.pending)
        return f"{day:%a %b %d} · {total} {label} · {total - count} fit · {count} pending. {self.detail}"


def _friday_order(data, active, visits, deadlines, *, first_sites=None, compare_home=False, preferred=frozenset()):
    remaining = list(visits)
    driving = 0
    comparison = ""
    lines = []
    for shift in active:
        label = f"{shift.provider} · {shift.minutes} minutes confirmed"
        if not remaining:
            lines.append(f"{label} · No remaining requests.")
            continue
        candidates = remaining
        if shift == active[0] and first_sites is not None:
            candidates = [v for v in remaining if v.site in first_sites]
        inputs, cutoffs = _friday_inputs(data, shift, deadlines)
        plan = _fit_route(inputs, shift.day, candidates, cutoffs, preferred=preferred)
        if compare_home and len(active) == 1 and shift.provider == data.first.provider:
            comparison = _travel_option(inputs, shift.day, candidates, cutoffs, plan)
        if not plan:
            lines.append(f"{label} · No visits fit.")
            continue
        driving += plan.drive_minutes
        stops = " → ".join(SITES[site] for site in plan.order)
        lines.append(f"{label} · {stops} · {', '.join(plan.scheduled)}. "
                     f"{plan.patient_minutes} patient minutes, {plan.drive_minutes} driving, "
                     f"{plan.overhead_minutes} setup and transitions, {plan.buffer_minutes} buffer, "
                     f"{plan.remaining_minutes} free." + stop_times(plan, data.travel))
        remaining = [v for v in remaining if v.id not in plan.scheduled]
    if remaining:
        lines.append("Still pending · " + ", ".join(sorted(v.id for v in remaining)) + ".")
    return FridayPlan(frozenset(v.id for v in remaining), driving, " ".join(lines) + comparison)


def _friday_plans(data, active, visits, deadlines, *, compare_home=False, preferred=frozenset()):
    # Keep both unrestricted orders first so a tie preserves the original preview.
    for order in permutations(active):
        yield _friday_order(data, order, visits, deadlines, compare_home=compare_home, preferred=preferred)
    if len(active) == 2:
        sites = sorted({visit.site for visit in visits})
        # Try reserving a subset of sites for the first route. The second clinician
        # can still pick up unfinished visits there, subject to their own eligibility.
        for size in range(1, min(len(sites), 4)):
            for group in combinations(sites, size):
                for order in permutations(active):
                    yield _friday_order(data, order, visits, deadlines, first_sites=group, preferred=preferred)


def _confirmed_friday(data, active, visits, deadlines, *, compare_home=False):
    candidates = _friday_plans(data, active, visits, deadlines, compare_home=compare_home)
    return min(candidates, key=lambda option: option.rank)


def _staffing_options(data, coverage, visits, deadlines, pending):
    """Compare extensions of the published Friday shifts without displacing any visits that fit."""
    durations = [(s.minutes, *(m for m in OPTIONS if m > s.minutes)) for s in coverage]
    baseline = sum(s.minutes for s in coverage)
    for minutes in product(*durations):
        added = sum(minutes) - baseline
        if not added:
            continue
        active = [replace(s, minutes=m) for s, m in zip(coverage, minutes) if m]
        # Use the route that the same shifts would actually display after confirmation.
        plan = _confirmed_friday(data, active, visits, deadlines)
        if plan.pending < pending:
            rank = (len(plan.pending), added, len(active), plan.driving, tuple(-m for m in minutes))
            yield rank, active, plan


@dataclass(frozen=True)
class FridayProposal:
    coverage: tuple
    active: tuple
    demand: tuple
    visits: tuple
    plan: FridayPlan

    def label(self):
        team = ", ".join(f"{s.provider} {s.minutes} min" for s in self.active)
        return f"Confirm suggested shifts · {self.active[0].day:%b %d} · {team}"

    def confirm(self, planner):
        """Recompute under the write lock, then append only the changed provider shifts."""
        with planner.practice.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            current = []
            capacity_lines(planner, planner.snapshot(), proposals=current)
            require(self in current)
            expected = {shift.provider: shift for shift in self.coverage}
            for shift in self.active:
                previous = expected[shift.provider]
                if shift.minutes != previous.minutes:
                    expected[shift.provider] = record_shift(db, planner, previous, shift.minutes)
            verify_coverage(db, planner, expected.values())


def staffing_option(data, coverage, visits, deadlines, pending, *, proposals=None, demand=()):
    if not pending:
        return ""
    options = _staffing_options(data, coverage, visits, deadlines, pending)
    best = min(options, key=lambda option: option[0], default=None)
    if not best:
        return " No additional visits fit the Friday shifts compared."
    rank, active, plan = best
    if proposals is not None:
        proposals.append(FridayProposal(tuple(coverage), tuple(active), demand, tuple(visits), plan))
    team = ", ".join(f"{s.provider} {s.minutes} min" for s in active)
    fitted = len(visits) - len(plan.pending)
    return (f" Friday staffing option · {team} · {rank[1]} extra provider minutes. "
            f"{fitted} of {len(visits)} fit · {len(plan.pending)} pending · {plan.driving} minutes driving. "
            "For review only. Coverage has not changed.")


def _friday_priorities(keep, extra, limits, active):
    yield keep
    if not keep:
        return
    yield frozenset()
    # A deadline sweep can let one extra displace a Friday visit at another
    # site. Try each time-sensitive addition alongside the protected requests.
    longest = max(shift.minutes for shift in active)
    if len(extra) > 1:
        urgent = (v.id for v in extra if limits.get(v.id, longest) < longest)
        for ref in sorted(urgent, key=lambda ref: (limits[ref], ref)):
            yield keep | {ref}


def friday_option(data, day, coverage, remaining, booked, departures):
    """Refit a Wednesday shortfall against confirmed Friday office shifts only."""
    active = [s for s in coverage if s.day == day and s.minutes]
    if not active or not remaining:
        return ""
    keep = frozenset(v.id for v in booked)
    start = datetime.combine(day, time(9), timezone.utc)
    extra = [v for v in remaining if v.id not in keep
             and (departures[v.id] is None or departures[v.id] > start)]
    if not extra:
        return ""
    visits = [*booked, *extra]
    limits = {v.id: (departures[v.id] - start) // timedelta(minutes=1)
              for v in visits if departures[v.id] is not None}
    # Try both deadline order and protecting Friday contacts first. A proposal
    # cannot use a second shift until it too has been confirmed for this date.
    priorities = _friday_priorities(keep, extra, limits, active)
    options = (plan for priority in priorities
               for plan in _friday_plans(data, active, visits, limits, preferred=priority)
               if keep.isdisjoint(plan.pending))
    best = min(options, key=lambda option: option.rank, default=None)
    if not best:
        return ""
    gained = sorted(v.id for v in extra if v.id not in best.pending)
    if not gained:
        return ""
    proposal = best.describe(day, len(visits), "considered")
    return (f" Separate office option · Move from Wednesday to {day:%a %b %d} for review · {', '.join(gained)}. "
            f"All {len(keep)} Friday requests retained. No requests changed. Proposed route · {proposal}")


def _coverage(planner):
    primary, second = shifts(planner), shifts(planner, SECOND)
    return {day: (primary[day], second[day]) for day in primary}


@dataclass
class WeekTotals:
    requested: int = 0
    minutes: int = 0
    pending: int = 0
    unmet: int = 0
    shifts: int = 0
    driving: int = 0

    def add(self, visits, remaining, shifts, driving):
        self.requested += len(visits)
        self.minutes += sum(v.minutes for v in visits)
        self.pending += len(remaining)
        self.unmet += sum(v.minutes for v in remaining)
        self.shifts += shifts
        self.driving += driving

    def describe(self, monday):
        return (f"Week of {monday:%b %d} · {self.requested} requested · {self.minutes} patient minutes · "
                f"{self.requested - self.pending} fit · {self.pending} pending ({self.unmet} patient minutes). "
                f"{self.shifts} provider minutes on requested dates · {self.driving} driving.")


def capacity_lines(planner, data, *, include_weeks=False, proposals=None):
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
    departures = {}
    deadlines = defaultdict(dict)
    for site, row, period in rows:
        start = datetime.combine(row.day, time(9), timezone.utc)
        block = data.second if row.day.weekday() == 2 else data.first
        end = start + timedelta(minutes=block.minutes)
        if period.end is not None and end > period.end:
            deadlines[row.day][row.resident] = (period.end - start) // timedelta(minutes=1)
        departures[row.resident] = period.end
        by_day[row.day].append(estimates[site, row.resident])
    coverage = _coverage(planner)
    compare_home = home_allowed(planner, data)
    totals = defaultdict(WeekTotals)
    lines = []
    for day, visits in sorted(by_day.items()):
        active = [s for s in coverage.get(day, ()) if s.minutes]
        week = totals[day - timedelta(days=day.weekday())]
        if active:
            friday = _confirmed_friday(data, active, visits, deadlines[day], compare_home=compare_home)
            line = friday.describe(day, len(visits), "requested")
            pending = [v for v in visits if v.id in friday.pending]
            week.add(visits, pending, sum(s.minutes for s in active), friday.driving)
        else:
            plan = None if day.weekday() == 4 else route_for_day(data, day, visits, deadlines[day])
            line = _describe(data, day, visits, deadlines[day], plan, compare_home=compare_home)
            pending = [v for v in visits if not plan or v.id not in plan.scheduled]
            minutes = {0: data.first.minutes, 2: data.second.minutes, 4: 0}
            week.add(visits, pending, minutes[day.weekday()], plan.drive_minutes if plan else 0)
            later = day + timedelta(days=2)
            if day.weekday() == 0:
                line += wednesday_option(data, day, pending, by_day.get(later, ()), departures)
            elif day.weekday() == 2:
                line += friday_option(data, later, coverage.get(later, ()), pending,
                                      by_day.get(later, ()), departures)
        if day in coverage and pending:
            demand = tuple(entry for entry in rows if entry[1].day == day)
            line += staffing_option(data, coverage[day], visits, deadlines[day], {v.id for v in pending},
                                    proposals=proposals, demand=demand)
        lines.append(line)
    require(coverage == _coverage(planner))
    require(data == planner.snapshot() and rows == queue.review_rows(planner, PRACTICE, ROSTERS))
    require(not compare_home or home_allowed(planner, data))
    if include_weeks:
        summary = ["Weekly coverage counts dated requests once, using primary routes and confirmed Friday shifts. "
                   "Driving includes existing work. Alternative routes and extra shifts are excluded."]
        summary.extend(week.describe(day) for day, week in totals.items())
        return [NOTE, *summary, *lines]
    return [NOTE, *lines]
