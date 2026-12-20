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


@dataclass(frozen=True)
class Allocation:
    shift: Shift
    assigned: tuple[Need, ...]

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


def _fits(need: Need, shift: Shift, start: int, busy: Busy) -> bool:
    if need.minutes is None or start + need.minutes > shift.patient_start + shift.usable:
        return False
    intervals = busy.get((shift.window.day, need.patient), ())
    return all(start + need.minutes <= left or start >= right for left, right in intervals)


def _fill(shift: Shift, waiting: dict[Need, tuple[Shift, ...]], busy: Busy) -> Allocation:
    cursor = shift.patient_start
    assigned = []
    while cursor < shift.patient_start + shift.usable:
        # Revisit a deferred resident when another visit advances the cursor.
        candidate = next((n for n, options in waiting.items()
                          if shift in options and _fits(n, shift, cursor, busy)), None)
        if candidate is None or candidate.minutes is None:
            break
        end = cursor + candidate.minutes
        busy.setdefault((shift.window.day, candidate.patient), []).append((cursor, end))
        assigned.append(candidate)
        del waiting[candidate]
        cursor = end
    return Allocation(shift, tuple(assigned))


def split_week(
    needs: Iterable[Need], shifts: Iterable[Shift], *, authorize: Check, in_service: Check,
) -> WeeklyPlan:
    """Fit restricted requests first, breaking ties by roster order.

    Both callbacks must check the full gross window, including travel. No
    assignment reserves time, extends a shift or removes a request from demand.
    """
    windows = _windows(shifts)
    requests = _requests(needs)
    options = {n: _options(n, windows, authorize, in_service) for n in requests}
    priority = sorted(requests, key=lambda n: (len(options[n].shifts), n.day is None, n.provider is None))
    waiting = {n: options[n].shifts for n in priority if options[n].shifts}
    busy: Busy = {}
    rows = tuple(_fill(shift, waiting, busy) for shift in windows)
    # Service lookups can outlive a grant checked at the start of the week preview.
    if any(authorize(n, row.shift.window) is not True for row in rows for n in row.assigned):
        raise PermissionError("Scheduling access changed. Refresh the site roster.")
    pending = tuple(Pending(n, options[n].pending_reason) for n in requests
                    if n in waiting or not options[n].shifts)
    return WeeklyPlan(rows, pending)
