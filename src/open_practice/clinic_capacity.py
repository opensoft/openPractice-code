"""Clinic availability after protecting synthetic rounds in one practice.

The adapter supplies authorized clinic windows and the current protected
blocks on every search and confirmation. All times are half-open local
minutes on one date. Rounds destinations and travel endpoints stay private.
"""

from bisect import bisect_right
from collections.abc import Iterable, Iterator
from dataclasses import replace
from datetime import date
from operator import itemgetter

from .group_scheduling import Window, _interval
from .rounds_simulator import Block
from .standing_capacity import Window as RoundsWindow


_Interval = tuple[int, int]


def _merge(intervals: list[_Interval]) -> list[_Interval]:
    merged = []
    for start, end in sorted(intervals):
        if merged and start <= merged[-1][1]:
            left, right = merged[-1]
            merged[-1] = left, max(right, end)
        else:
            merged.append((start, end))
    return merged


def _protected(reserved: Iterable[RoundsWindow]) -> dict[tuple[date, str], list[_Interval]]:
    by_provider = {}
    for row in reserved:
        if type(row) is not RoundsWindow or type(row.candidate.block) is not Block:
            raise ValueError("Supply dated rounds windows with full provider blocks.")
        block = row.candidate.block
        start = row.candidate.start
        end = start + block.minutes
        _interval(start, end)
        by_provider.setdefault((row.day, block.provider), []).append((start, end))
    return {key: _merge(intervals) for key, intervals in by_provider.items()}


def _free(window: Window, busy: list[_Interval]) -> Iterator[Window]:
    cursor = window.start
    # Merged intervals have increasing ends. Skip everything ending at or before the clinic.
    first = bisect_right(busy, cursor, key=itemgetter(1))
    for index in range(first, len(busy)):
        start, end = busy[index]
        if start >= window.end:
            break
        if start > cursor:
            yield replace(window, start=cursor, end=start)
        cursor = end
    if cursor < window.end:
        yield window if cursor == window.start else replace(window, start=cursor)


def clinic_windows(windows: Iterable[Window], reserved: Iterable[RoundsWindow]) -> tuple[Window, ...]:
    """Keep each clinic's eligibility and input order, splitting around protected time.

    A pending hold still occupies the provider across all sites until released
    by the caller. The entire block includes both drives, overhead and buffer.
    """
    if any(not isinstance(rows, Iterable) or isinstance(rows, (str, bytes)) for rows in (windows, reserved)):
        raise ValueError("Supply clinic and reserved rounds windows as collections.")
    protected = _protected(reserved)
    available = []
    for window in windows:
        if type(window) is not Window:
            raise ValueError("Supply clinic windows.")
        available.extend(_free(window, protected.get((window.day, window.provider), [])))
    return tuple(available)
