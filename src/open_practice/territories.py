"""Synthetic coverage and prospect comparisons for practice management.

Supply screened service areas, local day labels, qualification groups, and
verified physical site references. A route comparison uses one spare interval
after committed work. No calendar, directory, billing or outreach connection.
"""

from collections import defaultdict
from collections.abc import Iterable
from dataclasses import KW_ONLY, dataclass, replace
from decimal import Decimal
from fractions import Fraction
from itertools import pairwise
from math import ceil

from .rounds_simulator import Economics, Money, profitability, territory_gap


def _references(*values: str) -> None:
    if any(not isinstance(v, str) or not v or v != v.strip() for v in values):
        raise ValueError("Provide nonempty references without surrounding whitespace.")


def _counts(*values: int) -> None:
    if any(type(v) is not int or v < 0 for v in values):
        raise ValueError("Expected nonnegative whole numbers.")


@dataclass(frozen=True)
class Window:
    """One disjoint demand pool with at most one continuous uncovered interval."""

    area: str
    day: str
    skill: str
    demand: int
    capacity: int
    _: KW_ONLY
    gap_start: int = 0

    def __post_init__(self):
        _references(self.area, self.day, self.skill)
        _counts(self.demand, self.capacity, self.gap_start)
        if self.gap_start + territory_gap(self.demand, self.capacity) > 1440:
            raise ValueError("The uncovered interval must fit in one day.")


@dataclass(frozen=True)
class Shift:
    """Reserve travel and setup at the edges of a simulated provider shift."""

    area: str
    day: str
    skill: str
    start: int
    end: int
    before: int
    after: int
    _: KW_ONLY
    provider: str = "simulated"
    qualified: bool = True

    def __post_init__(self):
        _references(self.area, self.day, self.skill, self.provider)
        _counts(self.start, self.end, self.before, self.after)
        if self.start >= self.end or self.end > 1440 or type(self.qualified) is not bool:
            raise ValueError("Supply a valid shift and explicit qualification.")


@dataclass(frozen=True)
class CoverageRow:
    window: Window
    gap: int
    uncovered: tuple[tuple[int, int], ...]

    @property
    def remaining_gap(self) -> int:
        return sum(end - start for start, end in self.uncovered)

    @property
    def added(self) -> int:
        return self.gap - self.remaining_gap


@dataclass(frozen=True)
class Coverage:
    rows: tuple[CoverageRow, ...]
    net_spare: int
    gap: int
    added: int

    @property
    def remaining_gap(self) -> int:
        return self.gap - self.added


def _match(window: Window, intervals: Iterable[tuple[int, int]]) -> CoverageRow:
    """Subtract a union of qualified intervals, counting overlapping time once."""
    gap = territory_gap(window.demand, window.capacity)
    cursor, stop = window.gap_start, window.gap_start + gap
    uncovered = []
    for start, end in sorted(intervals):
        if start >= end or end <= cursor or start >= stop:
            continue
        if start > cursor:
            uncovered.append((cursor, start))
        cursor = max(cursor, end)
    if cursor < stop:
        uncovered.append((cursor, stop))
    return CoverageRow(window, gap, tuple(uncovered))


def coverage(windows: Iterable[Window], shifts: Iterable[Shift] = ()) -> Coverage:
    """Compare baseline net spare minutes with local shortfalls before and after."""
    pools, candidates = tuple(windows), tuple(shifts)
    if len({(w.area, w.day, w.skill) for w in pools}) != len(pools):
        raise ValueError("Supply one window per area, day and qualification.")
    ordered = sorted(candidates, key=lambda s: (s.provider, s.day, s.start))
    for a, b in pairwise(ordered):
        if (a.provider, a.day) == (b.provider, b.day) and a.end > b.start:
            raise ValueError("A simulated provider cannot work overlapping shifts.")
    intervals = defaultdict(list)
    for shift in candidates:
        if shift.qualified:
            intervals[shift.area, shift.day, shift.skill].append(
                (shift.start + shift.before, shift.end - shift.after)
            )
    rows = tuple(_match(w, intervals[w.area, w.day, w.skill]) for w in pools)
    return Coverage(rows, sum(w.capacity - w.demand for w in pools),
                    sum(r.gap for r in rows), sum(r.added for r in rows))


@dataclass(frozen=True)
class Prospect:
    """Per-stop costs exclude labor. Contact is minutes per projected visit."""

    site: str
    name: str
    detour: int
    visits: int
    contact: int
    setup: int
    direct_cost: Money = 0
    overhead: Money = 0
    _: KW_ONLY
    eligible: bool = True

    def __post_init__(self):
        _references(self.site, self.name)
        _counts(self.detour, self.visits, self.contact, self.setup)
        if self.contact == 0 or type(self.eligible) is not bool:
            raise ValueError("Supply positive visit time and explicit eligibility.")
        for cost in (self.direct_cost, self.overhead):
            if type(cost) not in (int, Decimal) or not Decimal(cost).is_finite() or cost < 0:
                raise ValueError("Supply nonnegative exact per-stop costs.")


@dataclass(frozen=True)
class Option:
    sites: tuple[str, ...]
    names: tuple[str, ...]
    visits: int
    detour: int
    minutes: int
    remaining: int
    shortfall: int
    economics: Economics
    break_even: int | None

    @property
    def fits(self) -> bool:
        return self.shortfall == 0


@dataclass(frozen=True)
class Comparison:
    options: tuple[Option, ...]
    combined: Option | None
    excluded: dict[str, str]
    duplicates: tuple[str, ...]


def _screen(prospects: Iterable[Prospect], active: Iterable[str]):
    if isinstance(active, str):
        raise ValueError("Supply a collection of active site references.")
    current = set(active)
    _references(*current)
    unique, excluded, duplicates = {}, {}, []
    for p in prospects:
        if p.site in current:
            excluded[p.site] = "Active site"
        elif not p.eligible:
            excluded[p.site] = "Not eligible for this route"
        elif p.site in unique:
            duplicates.append(p.site)
            if replace(p, name=unique[p.site].name) != unique[p.site]:
                excluded[p.site] = "Conflicting listings need review"
        else:
            unique[p.site] = p
    return tuple(p for k, p in unique.items() if k not in excluded), excluded, tuple(duplicates)


def _break_even(economics: Economics, visits: int, labor: Fraction) -> int | None:
    """Assume the same projected contact mix, with other stop costs fixed."""
    earned_after_contact = Fraction(economics.revenue) - labor
    if earned_after_contact <= 0:
        return None
    return ceil((economics.exact_cost - labor) * visits / earned_after_contact)


def _option(stops: tuple[Prospect, ...], detour: int, spare: int,
            hourly_cost: Money, net_per_visit: Money) -> Option:
    visits = sum(p.visits for p in stops)
    contact = sum(p.visits * p.contact for p in stops)
    minutes = detour + contact + sum(p.setup for p in stops)
    economics = profitability(visits, net_per_visit, minutes, hourly_cost,
                              sum(p.direct_cost for p in stops), sum(p.overhead for p in stops))
    break_even = _break_even(economics, visits, contact * Fraction(hourly_cost) / 60)
    return Option(tuple(p.site for p in stops), tuple(p.name for p in stops), visits, detour,
                  minutes, max(0, spare - minutes), max(0, minutes - spare), economics, break_even)


def compare_prospects(prospects: Iterable[Prospect], *, spare: int, hourly_cost: Money,
                      net_per_visit: Money, active: Iterable[str] = (),
                      combined_detour: int | None = None) -> Comparison:
    """Rank independent alternatives, then test one joint route against the same spare time.

    Supply a verified total incremental detour for the two distinct eligible
    stops together. Without that input the combined result is unavailable.
    """
    _counts(spare)
    stops, excluded, duplicates = _screen(prospects, active)
    options = [_option((p,), p.detour, spare, hourly_cost, net_per_visit) for p in stops]
    options.sort(key=lambda o: (not o.fits, o.detour, -o.visits, -o.remaining, o.sites))
    combined = None
    if combined_detour is not None:
        _counts(combined_detour)
        if len(stops) == 2:
            combined = _option(stops, combined_detour, spare, hourly_cost, net_per_visit)
    return Comparison(tuple(options), combined, excluded, duplicates)
