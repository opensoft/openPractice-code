"""Compare independent, synthetic on-demand options for one site and day.

The caller supplies authorized overflow in priority order, screened for the
full service window, and a directed snapshot with unambiguous endpoint IDs.
No option changes the queue, confirms a booking or reserves provider time.
"""

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date

from .group_scheduling import Need, Segment
from .rounds_eligibility import Credential, _absence, _day, _references
from .rounds_simulator import Block
from .rounds_travel import Capacity, Drive, capacity
from .weekly_capacity import _requests


@dataclass(frozen=True)
class Candidate:
    block: Block
    start: int
    confirmed: bool
    home_allowed: bool = False

    def __post_init__(self):
        _references(self.block.provider)
        if type(self.start) is not int or not 0 <= self.start < 1440:
            raise ValueError("Supply a departure minute on the selected day.")
        if type(self.confirmed) is not bool or type(self.home_allowed) is not bool:
            raise ValueError("Supply explicit confirmation and permission flags.")
        if self.block.transition:
            raise ValueError("A single patient segment cannot reserve per-visit transitions.")


@dataclass(frozen=True)
class Option:
    provider: str
    segment: Segment | None
    travel: Capacity | None
    fits: tuple[Need, ...]
    reason: str


def _exclusion(candidate: Candidate, site: str, cleared: set[str], absent: set[str]) -> str:
    block = candidate.block
    if site not in block.eligible_sites:
        return "Provider is ineligible for this site."
    if block.provider not in cleared:
        return "No active credential for this service and site."
    if block.provider in absent:
        return "Provider is on leave."
    if not candidate.confirmed:
        return "Calendar availability is unconfirmed."
    if not candidate.home_allowed and "home" in (block.start, block.end):
        return "Route permission is required."
    return ""


def _for_day(needs: Iterable[Need], day: date) -> tuple[Need, ...]:
    """One offer per patient and request on this day, even if supplied undated too."""
    selected = {}
    for need in _requests(needs):
        if need.day not in (None, day):
            continue
        previous = selected.setdefault((need.patient, need.reference), need)
        if (previous.minutes, previous.provider) != (need.minutes, need.provider):
            raise ValueError("Conflicting details for a single visit require review.")
    return tuple(selected.values())


def _fit(segment: Segment, requests: tuple[Need, ...]) -> tuple[tuple[Need, ...], str]:
    matching = [n for n in requests if n.provider in (None, segment.provider)]
    if not matching:
        return (), "No requests match the date and provider."
    remaining = segment.minutes
    fits = []
    for need in matching:
        if need.minutes is not None and need.minutes <= remaining:
            fits.append(need)
            remaining -= need.minutes
    if fits:
        return tuple(fits), ""
    if all(n.minutes is None for n in matching):
        return (), "Visit duration needs review."
    return (), "No matching visit fits the available time."


def _rank(option: Option):
    if option.travel is None:
        return (1, 0, 0)
    return (0, -len(option.fits), option.travel.outbound + option.travel.inbound)


def compare(practice: str, site: str, day: date, service: str, candidates: Iterable[Candidate],
            needs: Iterable[Need], credentials: Iterable[Credential], estimates: Iterable[Drive],
            *, setup: int = 5, leave: Iterable[tuple[str, date]] = ()) -> tuple[Option, ...]:
    """Rank by visits fitting, then driving, preserving roster order for ties.

    Each confirmed segment contains net patient time. A visit may fit multiple
    alternatives. Do not combine the results as simultaneous coverage.
    """
    _references(practice, site, service)
    _day(day)
    if type(setup) is not int or setup < 0:
        raise ValueError("Supply nonnegative setup minutes.")
    requests = _for_day(needs, day)
    cleared = {c.provider for c in credentials
               if (c.practice, c.site, c.service) == (practice, site, service) and c.valid(day)}
    absent = _absence(leave, day)
    snapshot = tuple(estimates)
    options = []
    for candidate in candidates:
        block = candidate.block
        reason = _exclusion(candidate, site, cleared, absent)
        if reason:
            options.append(Option(block.provider, None, None, (), reason))
            continue
        route = capacity(block, site, day, candidate.start, setup, snapshot,
                         home_allowed=candidate.home_allowed)
        if route is None:
            options.append(Option(block.provider, None, None, (),
                                  "No verified travel window with usable patient time."))
            continue
        segment = Segment(day, block.provider, route.minutes, "on-demand", True, route.start)
        fits, reason = _fit(segment, requests)
        options.append(Option(block.provider, segment, route, fits, reason))
    return tuple(sorted(options, key=_rank))
