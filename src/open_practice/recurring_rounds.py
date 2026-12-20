"""Preview one resident's repeating requests against remaining practice capacity.

The caller scopes all inputs to one practice, site and service period. Use a
stable Need.reference per series. Dates are local, and the week begins Monday.
A preview neither changes the demand queue nor reserves provider time.
"""

from bisect import bisect_left
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import date

from .group_scheduling import Need, Segment, _rounds_capacity


def _positive(value: int) -> None:
    if type(value) is not int or value < 1:
        raise ValueError("Use positive whole numbers for frequency, spacing and count.")


@dataclass(frozen=True)
class Pattern:
    """Repeat weekdays (Monday=0) every N weeks from the week containing start."""

    start: date
    weekdays: tuple[int, ...]
    count: int | None = None
    through: date | None = None
    every_weeks: int = 1
    min_days: int = 1

    def __post_init__(self):
        if type(self.start) is not date or (self.count is None) == (self.through is None):
            raise ValueError("Supply a start date and either count or inclusive end date.")
        if self.through is not None and (type(self.through) is not date or self.through < self.start):
            raise ValueError("End date cannot precede the start date.")
        if self.count is not None:
            _positive(self.count)
        _positive(self.every_weeks)
        _positive(self.min_days)
        if not isinstance(self.weekdays, tuple) or not self.weekdays:
            raise ValueError("Select at least one weekday.")
        if any(type(d) is not int or not 0 <= d <= 6 for d in self.weekdays):
            raise ValueError("Use weekday numbers 0 through 6.")
        if len(set(self.weekdays)) != len(self.weekdays):
            raise ValueError("Select each weekday only once.")

    def dates(self) -> tuple[date, ...]:
        """Count scheduled dates, including any later skipped or pending dates."""
        start = self.start.toordinal()
        end = (self.through or date.max).toordinal()
        monday = start - self.start.weekday()
        weekdays = sorted(self.weekdays)
        dates = []
        for week in range(monday, end + 1, 7 * self.every_weeks):
            for weekday in weekdays:
                if start <= week + weekday <= end:
                    dates.append(date.fromordinal(week + weekday))
                    if len(dates) == self.count:
                        return tuple(dates)
        if self.count is not None:
            raise ValueError("Requested count exceeds the supported calendar.")
        return tuple(dates)


@dataclass(frozen=True)
class Occurrence:
    need: Need
    status: str
    reason: str
    segment: Segment | None = None


def _by_day(segments: Iterable[Segment]) -> dict[date, list[Segment]]:
    result = {}
    for segment in segments:
        result.setdefault(segment.day, []).append(segment)
    return result


def _existing(need: Need, existing: Iterable[Need]) -> dict[date, Need]:
    requests = {}
    for item in existing:
        if item.day is None or (item.patient, item.reference) != (need.patient, need.reference):
            continue
        if requests.setdefault(item.day, item) != item:
            raise ValueError("Conflicting existing requests for this date.")
    return requests


def _coverage(need: Need, capacity: list[Segment], unconfirmed: list[Segment]) -> Occurrence:
    if need.minutes is None:
        return Occurrence(need, "pending", "Visit duration needs review.")

    def fits(segment: Segment) -> bool:
        return need.provider in (None, segment.provider) and segment.minutes >= need.minutes

    for segment in capacity:
        if fits(segment):
            return Occurrence(need, "available", "Fits approved capacity.", segment)
    if any(fits(s) for s in unconfirmed):
        return Occurrence(need, "pending", "On-demand coverage needs confirmation.")
    return Occurrence(need, "pending", "No eligible provider has enough time.")


def _too_close(day: date, previous: date | None, existing: list[date], minimum: int) -> bool:
    if previous is not None and (day - previous).days < minimum:
        return True
    index = bisect_left(existing, day)
    neighbors = existing[max(0, index - 1):index + 1]
    return any(abs((day - other).days) < minimum for other in neighbors)


def preview_recurring(
    need: Need, pattern: Pattern, segments: Iterable[Segment], *,
    authorize: Callable[[Need], bool], in_service: Callable[[Need], bool],
    skip: Iterable[date] = (), existing: Iterable[Need] = (),
) -> tuple[Occurrence, ...]:
    """Evaluate each occurrence independently, preserving required provider and spacing.

    Supply remaining, eligible segments after other reservations. Existing
    requests in this series take precedence over new proposals and skips.
    """
    if need.day is not None:
        raise ValueError("Use an undated need and specify the start in the pattern.")
    dates = pattern.dates()
    skipped = set(skip)
    if not skipped.issubset(dates):
        raise ValueError("Skip only dates in this series.")
    prior = _existing(need, existing)
    ordered = sorted(prior)
    segments = tuple(segments)
    capacity = _by_day(_rounds_capacity(segments))
    unconfirmed = _by_day(s for s in segments if s.mode == "on-demand" and not s.confirmed)
    previous = None
    rows = []
    for day in dates:
        dated = Need(need.patient, need.reference, need.minutes, day, need.provider)
        effective = prior.get(day, dated)
        if authorize(effective) is not True:
            row = Occurrence(dated, "pending", "Scheduling permission needs review.")
        elif in_service(effective) is not True:
            row = Occurrence(dated, "pending", "Resident service needs review.")
        elif day in prior:
            row = Occurrence(effective, "existing", "Already requested.")
        elif day in skipped:
            row = Occurrence(dated, "skipped", "Skipped for this date.")
        elif _too_close(day, previous, ordered, pattern.min_days):
            row = Occurrence(dated, "pending", "Minimum visit spacing would be violated.")
        else:
            row = _coverage(dated, capacity.get(day, []), unconfirmed.get(day, []))
        if row.status == "available":
            previous = day
        rows.append(row)
    return tuple(rows)
