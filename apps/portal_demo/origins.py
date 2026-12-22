"""Advisory alternatives for one staff proposal. No address or calendar updates."""

from dataclasses import replace
from itertools import product

from open_practice.rounds_simulator import simulate

from practice import SITES
from rounds import PROVIDER, STAFF


# Synthetic, directed morning allowances for Dr. Choi's fictional north home.
_HOME = {("home", "N1"): 6, ("N1", "home"): 9, ("home", "N2"): 8, ("N2", "home"): 7,
         ("home", "S1"): 36, ("S1", "home"): 34, ("home", "S2"): 32, ("S2", "home"): 35}
_LABEL = {"office": "Practice office", "home": "Provider home"}


def _clock(minutes):
    hour, minute = divmod(minutes, 60)
    return f"{hour:02}:{minute:02}"


def stop_times(plan, travel, start="office", end="office"):
    """Project the chosen route, leaving the reserve and unused time after arrival."""
    cursor = 9 * 60
    origin = start
    lines = []
    for stop in plan.stops:
        arrival = cursor + travel[origin, stop.site]
        cursor = arrival + stop.overhead_minutes + stop.patient_minutes
        count = len(stop.scheduled)
        visits = "1 visit" if count == 1 else f"{count} visits"
        lines.append(f"{SITES[stop.site]} · {_clock(arrival)}–{_clock(cursor)} UTC · "
                     f"{visits} · {stop.patient_minutes} patient minutes.")
        origin = stop.site
    if not lines:
        return ""
    lines.append(f"Finish {_clock(cursor + travel[origin, end])} UTC.")
    return " " + " ".join(lines)


def _compare(block, plan, data, travel):
    """Keep the stop order and every proposed visit. Count any additional capacity."""
    keep = set(plan.scheduled)
    visits = sorted((v for v in data.visits if v.site in plan.order), key=lambda v: v.id not in keep)
    choices = []
    for start, end in product(_LABEL, repeat=2):
        candidate = simulate(replace(block, start=start, end=end), visits, travel, data.overhead,
                             required=plan.order, baseline=plan.order).baseline
        if candidate and keep.issubset(candidate.scheduled):
            choices.append((start, end, candidate))
    # Prefer the office on ties. Report only verified, feasible alternatives.
    choices.sort(key=lambda row: (len(row[2].pending), row[2].drive_minutes, row[:2].count("home")))
    return choices


def home_allowed(planner, data):
    return (planner.check("review") and planner.check("schedule")
            and (STAFF, PROVIDER) in planner.practice.home_permissions
            and data.first.provider == data.second.provider == PROVIDER)


def dated_option(data, office, fit):
    """Compare independent endpoints while retaining every visit in the office route."""
    travel = {**data.travel, **_HOME}
    keep = set(office.scheduled) if office else set()
    options = []
    for start, end in product(_LABEL, repeat=2):
        if start == end == "office":
            continue
        block = replace(data.first, start=start, end=end)
        plan = fit(replace(data, first=block, travel=travel))
        if not plan or not keep.issubset(plan.scheduled):
            continue
        gained = len(plan.scheduled) - len(keep)
        if gained or (office and plan.drive_minutes < office.drive_minutes):
            rank = -gained, plan.drive_minutes, (start, end).count("home")
            options.append((rank, start, end, plan))
    if not options:
        return None
    _, start, end, plan = min(options, key=lambda choice: choice[0])
    return _LABEL[start], _LABEL[end], plan, stop_times(plan, travel, start, end)


def alternatives(planner, data, result):
    """Render transient staff-only choices separately from the decision being saved."""
    if not home_allowed(planner, data):
        return ()
    travel = {**data.travel, **_HOME}
    cards = []
    for day, block, plan in zip(("Monday", "Wednesday"), (data.first, data.second), result.proposal):
        choices = _compare(block, plan, data, travel)
        lines = []
        for i, (start, end, candidate) in enumerate(choices):
            prefix = "Suggested · " if i == 0 and len(choices) > 1 else ""
            lines.append(f"{prefix}Start from {_LABEL[start]} · Finish at {_LABEL[end]} · "
                         f"{candidate.drive_minutes} min driving · {len(candidate.scheduled)} visits · "
                         f"{len(candidate.pending)} waiting · {candidate.remaining_minutes} min free")
        if len(choices) > 1:
            cards.append((day + " travel options", lines))
    return tuple(cards) if home_allowed(planner, data) else ()
