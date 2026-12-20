"""Read-only weekly rounds preview for one currently authorized site roster.

The adapter supplies remaining requests and prequalified provider windows with
reviewed travel allowances. All times are minutes on the same local clock.
"""

from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import date

from .group_scheduling import Need, Segment, _rounds_capacity


@dataclass(frozen=True)
class Shift:
    """The gross window includes prior commitments, arrival, setup and return."""

    window: Segment
    inbound: int
    outbound: int
    setup: int = 0
    committed: int = 0
    buffer: int = 0

    def __post_init__(self):
        costs = (self.inbound, self.outbound, self.setup, self.committed, self.buffer)
        if any(type(value) is not int or not 0 <= value <= 1440 for value in costs):
            raise ValueError("Supply nonnegative whole minutes for every travel leg and allowance.")

    @property
    def patient_start(self) -> int:
        before = self.committed + self.inbound + self.setup
        return self.window.start + min(self.window.minutes, before)

    @property
    def net_minutes(self) -> int:
        end = self.window.start + self.window.minutes - self.outbound - self.buffer
        return max(0, end - self.patient_start)

    @property
    def usable(self) -> int:
        if self.window.mode == "on-demand" and not self.window.confirmed:
            return 0
        return self.net_minutes

    def patient_segment(self) -> Segment:
        """Pass this net capacity to other schedulers, excluding protected time."""
        window = self.window
        return Segment(window.day, window.provider, self.net_minutes, window.mode,
                       window.confirmed, self.patient_start)


@dataclass(frozen=True)
class Allocation:
    shift: Shift
    assigned: tuple[Need, ...]
    starts: tuple[int, ...]

    @property
    def used(self) -> int:
        return sum(n.minutes for n in self.assigned if n.minutes is not None)

    @property
    def remaining(self) -> int:
        return self.shift.usable - self.used


@dataclass(frozen=True)
class Pending:
    need: Need
    reason: str


@dataclass(frozen=True)
class WeeklyPlan:
    rows: tuple[Allocation, ...]
    pending: tuple[Pending, ...]


@dataclass(frozen=True)
class _Options:
    shifts: tuple[Shift, ...]
    pending_reason: str


Check = Callable[[Need, Segment], bool]
Busy = dict[tuple[date, str], list[tuple[int, int]]]


def _windows(shifts: Iterable[Shift]) -> list[Shift]:
    ordered = sorted(shifts, key=lambda s: (s.window.day, s.window.start, s.window.provider))
    # Validate overlaps against the entire trip, including both drive legs.
    _rounds_capacity(s.window for s in ordered)
    if ordered and (ordered[-1].window.day - ordered[0].window.day).days >= 7:
        raise ValueError("Use a single seven-day planning horizon.")
    return ordered


def _requests(needs: Iterable[Need]) -> tuple[Need, ...]:
    requests = {}
    for need in needs:
        key = (need.patient, need.reference, need.day)
        if requests.setdefault(key, need) != need:
            raise ValueError("Conflicting details for a single request require review.")
    return tuple(requests.values())


def _options(
    need: Need, shifts: list[Shift], authorize: Check, in_service: Check,
) -> _Options:
    if need.minutes is None:
        return _Options((), "Visit duration needs review.")
    matches = [s for s in shifts if need.day in (None, s.window.day)
               and need.provider in (None, s.window.provider)]
    if not matches:
        return _Options((), "No matching date and provider this week.")
    permitted = [s for s in matches if authorize(need, s.window) is True]
    if not permitted:
        return _Options((), "Scheduling permission must cover the full window.")
    active = [s for s in permitted if in_service(need, s.window) is True]
    if not active:
        return _Options((), "Resident service must cover the full window.")
    choices = tuple(s for s in active if s.usable >= need.minutes)
    if any(s.usable == 0 and s.net_minutes >= need.minutes for s in active):
        return _Options(choices, "On-demand coverage needs confirmation.")
    return _Options(choices, "No remaining approved slot fits this visit.")


def _first_start(need: Need, shift: Shift, cursor: int, busy: Busy) -> int | None:
    if need.minutes is None:
        return None
    for left, right in sorted(busy.get((shift.window.day, need.patient), ())):
        if cursor + need.minutes <= left:
            break
        cursor = max(cursor, right)
    if cursor + need.minutes > shift.patient_start + shift.usable:
        return None
    return cursor


def _next_visit(shift, waiting, cursor, busy):
    best = None
    for need, options in waiting.items():
        if shift not in options:
            continue
        start = _first_start(need, shift, cursor, busy)
        if start == cursor:
            return need, start
        if start is not None and (best is None or start < best[1]):
            best = need, start
    return best


def _fill(shift: Shift, waiting: dict[Need, tuple[Shift, ...]], busy: Busy) -> Allocation:
    cursor = shift.patient_start
    assigned, starts = [], []
    while cursor < shift.patient_start + shift.usable:
        slot = _next_visit(shift, waiting, cursor, busy)
        if slot is None:
            break
        candidate, start = slot
        cursor = start + candidate.minutes
        busy.setdefault((shift.window.day, candidate.patient), []).append((start, cursor))
        assigned.append(candidate)
        starts.append(start)
        del waiting[candidate]
    return Allocation(shift, tuple(assigned), tuple(starts))


def _allocate(windows, priority, options):
    waiting = {n: options[n].shifts for n in priority if options[n].shifts}
    busy: Busy = {}
    rows = tuple(_fill(shift, waiting, busy) for shift in windows)
    return rows, set(waiting)


def _best_split(windows, requests, options):
    def priority(need):
        return len(options[need].shifts), need.day is None, need.provider is None

    ordered = sorted(requests, key=priority)
    rows, waiting = _allocate(windows, ordered, options)
    if waiting:
        # Retry once for fragmented capacity. Never displace a previously fitting request.
        longest = sorted(ordered, key=lambda n: (priority(n), -(n.minutes or 0)))
        if ordered != longest:
            alternative, pending = _allocate(windows, longest, options)
            if pending < waiting:
                return alternative, pending
    return rows, waiting


def split_week(
    needs: Iterable[Need], shifts: Iterable[Shift], *, authorize: Check, in_service: Check,
) -> WeeklyPlan:
    """Prefer constrained requests, then roster order, with one bounded packing retry.

    Both callbacks must check the full gross window, including travel. No
    assignment reserves time, extends a shift or removes a request from demand.
    """
    windows = _windows(shifts)
    requests = _requests(needs)
    options = {n: _options(n, windows, authorize, in_service) for n in requests}
    rows, waiting = _best_split(windows, requests, options)
    # A resident may transfer while other visits are being evaluated.
    if any(in_service(n, row.shift.window) is not True for row in rows for n in row.assigned):
        raise PermissionError("Resident service changed. Refresh the site roster.")
    # Service lookups can outlive a grant checked at the start of the week preview.
    if any(authorize(n, row.shift.window) is not True for row in rows for n in row.assigned):
        raise PermissionError("Scheduling access changed. Refresh the site roster.")
    pending = tuple(Pending(n, options[n].pending_reason) for n in requests
                    if n in waiting or not options[n].shifts)
    return WeeklyPlan(rows, pending)
