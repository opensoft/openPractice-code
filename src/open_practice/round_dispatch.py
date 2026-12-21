"""Synthetic staff-reported travel for one practice site, in local day minutes.

The adapter authorizes the current assignment and grant for each event. It must
not re-enter this tracker during authorization. Travel reports never change a
calendar, start patient contact or record attendance for payroll.
"""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import date
from threading import Lock

from .group_scheduling import Segment, _references


@dataclass(frozen=True, slots=True)
class Trip:
    segment: Segment
    departed: int
    departed_by: str
    arrived: int | None = None
    arrived_by: str | None = None


def _departure(prior: Trip | None, segment: Segment, actor: str, minute: int) -> Trip:
    if prior is None:
        return Trip(segment, minute, actor)
    if (prior.departed_by, prior.departed) != (actor, minute):
        raise ValueError("A different departure is already recorded.")
    return prior


def _arrival(prior: Trip | None, actor: str, minute: int) -> Trip:
    if prior is None or minute <= prior.departed:
        raise ValueError("Arrival must follow a recorded departure on the same day.")
    if prior.arrived is None:
        return Trip(prior.segment, prior.departed, prior.departed_by, minute, actor)
    if (prior.arrived_by, prior.arrived) != (actor, minute):
        raise ValueError("A different arrival is already recorded.")
    return prior


class RoundDispatch:
    """One trip per provider and date, bound to the exact published patient window."""

    def __init__(
        self, practice: str, site: str, *, authorize: Callable[[str, str, str, Segment], bool],
    ):
        _references(practice, site)
        self._practice = practice
        self._site = site
        self._authorize = authorize
        self._lock = Lock()
        self._trips: dict[tuple[date, str], Trip] = {}

    def get(self, segment: Segment) -> Trip | None:
        """Trusted snapshot. The caller must verify current access before display."""
        with self._lock:
            trip = self._trips.get((segment.day, segment.provider))
            return trip if trip is not None and trip.segment == segment else None

    def completed_trip(self, actor, practice, site, segment):
        """Authorize a completed trip for the exact provider window."""
        if (practice, site) != (self._practice, self._site):
            raise PermissionError("Select the original dispatch site.")
        self._require(actor, segment)
        trip = self.get(segment)
        if trip is None or trip.arrived is None:
            raise ValueError("A completed trip is required.")
        return trip

    def _require(self, actor: str, segment: Segment) -> None:
        if self._authorize(actor, self._practice, self._site, segment) is not True:
            raise PermissionError("Recheck dispatch access and current provider assignment.")

    def _record(self, actor: str, segment: Segment, minute: int, *, arriving: bool) -> Trip:
        _references(actor)
        if type(segment) is not Segment or not segment.confirmed or not segment.minutes:
            raise ValueError("Select a confirmed window with patient time.")
        if type(minute) is not int or not 0 <= minute < 1440:
            raise ValueError("Supply a whole minute on the trip date.")
        key = segment.day, segment.provider
        with self._lock:
            self._require(actor, segment)
            prior = self._trips.get(key)
            if prior is not None and prior.segment != segment:
                raise ValueError("The recorded trip belongs to another provider window.")
            trip = _arrival(prior, actor, minute) if arriving else _departure(prior, segment, actor, minute)
            self._require(actor, segment)
            self._trips[key] = trip
            return trip

    def depart(self, actor: str, segment: Segment, minute: int) -> Trip:
        return self._record(actor, segment, minute, arriving=False)

    def arrive(self, actor: str, segment: Segment, minute: int) -> Trip:
        return self._record(actor, segment, minute, arriving=True)
