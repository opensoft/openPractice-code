"""Read-only, synthetic standing rounds for one site and service.

Supply one authorized candidate per local date. Recheck credentials, leave,
confirmation and both travel legs independently of resident demand.
"""

from collections.abc import Iterable
from dataclasses import dataclass, replace
from datetime import date

from .group_scheduling import Segment
from .relief_coverage import Candidate, compare
from .rounds_eligibility import Credential, _day, _references
from .rounds_travel import Capacity, Drive


@dataclass(frozen=True)
class Window:
    day: date
    mode: str
    candidate: Candidate

    def __post_init__(self):
        _day(self.day)
        if self.mode not in ("fixed", "flexible", "on-demand"):
            raise ValueError("Select a fixed, flexible or on-demand window.")
        if not isinstance(self.candidate, Candidate):
            raise ValueError("Supply one provider candidate for this date.")


@dataclass(frozen=True)
class Row:
    day: date
    mode: str
    provider: str
    segment: Segment | None
    reason: str
    travel: Capacity | None


def plan(practice: str, site: str, service: str, windows: Iterable[Window],
         credentials: Iterable[Credential], estimates: Iterable[Drive], *,
         setup: int = 5, leave: Iterable[tuple[str, date]] = ()) -> tuple[Row, ...]:
    """Return chronological net segments or the reason each date is unavailable."""
    _references(practice, site, service)
    if type(setup) is not int or setup < 0:
        raise ValueError("Supply nonnegative setup minutes.")
    ordered = sorted(windows, key=lambda window: window.day)
    if len({window.day for window in ordered}) != len(ordered):
        raise ValueError("Supply only one window per date.")

    roster, absences = tuple(credentials), tuple(leave)
    drives: dict[date, list[Drive]] = {}
    for drive in estimates:
        drives.setdefault(drive.day, []).append(drive)
    rows = []
    for window in ordered:
        option, = compare(practice, site, window.day, service, (window.candidate,), (),
                          roster, drives.get(window.day, ()), setup=setup, leave=absences)
        # A verified segment is usable even though no visits were requested.
        segment = replace(option.segment, mode=window.mode) if option.segment else None
        rows.append(Row(window.day, window.mode, option.provider, segment,
                        "" if segment else option.reason, option.travel))
    return tuple(rows)
