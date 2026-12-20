"""Synthetic clinician substitution for one site's booked rounds on one day.

Trusted adapters supply the original reservations and confirmed net capacity.
They verify the full current set, access, admission, eligibility and calendar
on every action. No changes are made to bookings, attendance or payroll.
"""

from collections.abc import Callable, Iterable
from dataclasses import dataclass, replace
from datetime import datetime
from threading import Lock
from uuid import uuid4

from .group_scheduling import Need, Segment, _interval, _references
from .standing_book import Reservation


_DENIED = "Recheck access and the current coverage proposal."
_DECISIONS = {"accept": "accepted", "decline": "declined"}


@dataclass(frozen=True, slots=True)
class Offer:
    reference: str
    originals: tuple[Reservation, ...]
    segment: Segment
    proposed_by: str
    status: str = "proposed"
    decided_by: str | None = None


def _validate_visit(visit: Reservation, segment: Segment) -> None:
    if type(visit) is not Reservation or type(visit.need) is not Need:
        raise ValueError("Supply original standing reservations.")
    _references(visit.provider)
    _interval(visit.start, visit.end)
    if not isinstance(visit.service_start, datetime) or visit.service_start.utcoffset() is None:
        raise ValueError("Each visit requires an admission time with a time zone.")
    if visit.need.day != segment.day or visit.need.minutes != visit.end - visit.start:
        raise ValueError("Keep the original visit date and duration.")
    if visit.provider == segment.provider or visit.need.provider is not None:
        raise ValueError("Choose a different clinician only for visits allowing substitution.")
    if visit.start < segment.start or visit.end > segment.start + segment.minutes:
        raise ValueError("The substitute must cover each original time in full.")


def _validate(originals: tuple[Reservation, ...], segment: Segment) -> None:
    if not originals or type(segment) is not Segment or not segment.confirmed:
        raise ValueError("Select booked visits and confirmed replacement capacity.")
    for visit in originals:
        _validate_visit(visit, segment)
    if len({v.provider for v in originals}) != 1:
        raise ValueError("Select visits for one absent clinician.")
    if len({(v.need.patient, v.need.reference) for v in originals}) != len(originals):
        raise ValueError("Include each occurrence only once.")
    ordered = sorted(originals, key=lambda v: v.start)
    if any(left.end > right.start for left, right in zip(ordered, ordered[1:])):
        raise ValueError("One replacement clinician cannot cover overlapping visits.")


class CoverBook:
    """One decision per proposal. The authorization callback must not re-enter the book."""

    def __init__(
        self, *, authorize: Callable[[str, str, tuple[Reservation, ...], Segment], bool],
    ):
        self._authorize = authorize
        self._lock = Lock()
        self._history: list[Offer] = []
        self._requests: dict[tuple[str, str], int] = {}

    @property
    def history(self) -> tuple[Offer, ...]:
        """Trusted snapshots only. Filter for current access before display."""
        with self._lock:
            return tuple(self._history)

    @property
    def current(self) -> Offer | None:
        with self._lock:
            return self._history[-1] if self._history else None

    def _require(self, actor: str, action: str, originals: tuple[Reservation, ...], segment: Segment) -> None:
        if self._authorize(actor, action, originals, segment) is not True:
            raise PermissionError(_DENIED)

    def propose(self, actor: str, originals: Iterable[Reservation], segment: Segment, key: str) -> Offer:
        """Retain the original visits unchanged. Only a decline allows a new proposal."""
        _references(actor, key)
        visits = tuple(originals)
        _validate(visits, segment)
        request = actor, key
        with self._lock:
            self._require(actor, "propose", visits, segment)
            if request in self._requests:
                prior = self._history[self._requests[request]]
                if (prior.originals, prior.segment) != (visits, segment):
                    raise ValueError("The request key already has different coverage terms.")
                return prior
            if self._history:
                last = self._history[-1]
                if last.status != "declined":
                    raise ValueError("This day already has a coverage proposal or decision.")
                if (last.segment.day, last.originals[0].provider) != (segment.day, visits[0].provider):
                    raise ValueError("Use a separate book for another day or absent clinician.")
            offer = Offer(uuid4().hex, visits, segment, actor)
            self._require(actor, "propose", visits, segment)
            self._requests[request] = len(self._history)
            self._history.append(offer)
            return offer

    def respond(self, actor: str, reference: str, action: str, *,
                current: Callable[[], bool] = lambda: True) -> Offer:
        """Decide only the current proposal, preserving the first decision and its actor."""
        _references(actor, reference, action)
        if action not in _DECISIONS:
            raise ValueError("Choose accept or decline.")
        with self._lock:
            if not self._history or self._history[-1].reference != reference:
                raise PermissionError(_DENIED)
            offer = self._history[-1]
            self._require(actor, action, offer.originals, offer.segment)
            status = _DECISIONS[action]
            if offer.status != "proposed":
                if current() is not True:
                    raise PermissionError(_DENIED)
                if (offer.status, offer.decided_by) != (status, actor):
                    raise ValueError("The coverage proposal already has a decision.")
                return offer
            updated = replace(offer, status=status, decided_by=actor)
            self._require(actor, action, offer.originals, offer.segment)
            if current() is not True:
                raise PermissionError(_DENIED)
            self._history[-1] = updated
            return self._history[-1]
