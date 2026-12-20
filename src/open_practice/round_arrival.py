"""Read-only arrival and visit timing for one synthetic rounds trip.

Use whole minutes from midnight on the segment's unambiguous local date.
Actual events must occur on that date. Predicted offsets may exceed midnight
so a late trip never wraps around or silently loses overrun minutes.
"""

from dataclasses import dataclass

from .group_scheduling import Segment, _interval, _minutes


@dataclass(frozen=True, slots=True)
class Forecast:
    """Planned departure, arrival range, nominal visit starts and time at risk."""

    departure: int
    earliest: int
    latest: int
    starts: tuple[int, ...]
    overrun: int


def _arrival(departure: int, outbound: int, uncertainty: int,
             departed: int | None, arrived: int | None) -> tuple[int, int, int]:
    for event in (departed, arrived):
        if event is not None and (type(event) is not int or not 0 <= event < 1440):
            raise ValueError("Supply actual event minutes on the segment date.")
    if arrived is not None:
        if departed is not None and arrived < departed:
            raise ValueError("Arrival cannot precede the actual departure.")
        return arrived, arrived, arrived
    leave = departure if departed is None else departed
    expected = leave + outbound
    return expected, max(leave, expected - uncertainty), expected + uncertainty


def forecast(segment: Segment, visits: tuple[tuple[int, int], ...], *, outbound: int,
             setup: int = 5, departed: int | None = None, arrived: int | None = None,
             uncertainty: int = 5) -> Forecast:
    """Forecast the booked, half-open visit intervals in their original order.

    The segment is net patient time after reserving travel, setup and buffer.
    A reported arrival supersedes the travel estimate even without a departure
    report. Uncertainty affects only the arrival range. Visits keep their full
    durations and never start early. Gaps absorb delay before it carries over.
    Overrun measures nominal minutes past the net end, leaving all protected
    time reserved. This projection neither moves nor extends a booking.
    """
    if type(segment) is not Segment or not segment.confirmed:
        raise ValueError("Supply a confirmed patient segment.")
    if type(visits) is not tuple or not visits:
        raise ValueError("Supply a nonempty tuple of booked visits.")
    for duration in (outbound, setup, uncertainty):
        _minutes(duration, 0)
    departure = segment.start - setup - outbound
    if departure < 0:
        raise ValueError("Planned departure must fall on the segment date.")
    expected, earliest, latest = _arrival(departure, outbound, uncertainty, departed, arrived)

    deadline = segment.start + segment.minutes
    previous_end = segment.start
    ready = expected + setup
    starts = []
    for visit in visits:
        if type(visit) is not tuple or len(visit) != 2:
            raise ValueError("Provide a start and end for each booked visit.")
        start, end = visit
        _interval(start, end)
        if start < previous_end or end > deadline:
            raise ValueError("Use ordered, nonoverlapping visits within the segment.")
        predicted = max(start, ready)
        starts.append(predicted)
        ready = predicted + (end - start)
        previous_end = end
    return Forecast(departure, earliest, latest, tuple(starts), max(0, ready - deadline))
