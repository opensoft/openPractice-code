"""Synthetic confirmations for one site's published recurring rounds.

Use selected server-side preview rows, never client-supplied terms. The adapter
checks current scope, admission, eligibility and request terms for each window.
It must not call back into the book. No calendar or roster writes occur.
"""

from collections.abc import Callable, Iterable
from dataclasses import dataclass, replace
from datetime import date, datetime, timezone
from threading import Lock

from .group_scheduling import Need, Segment, _references
from .recurring_rounds import Occurrence


@dataclass(frozen=True, slots=True)
class Reservation:
    need: Need
    service_start: datetime
    provider: str
    start: int
    end: int


@dataclass(frozen=True, slots=True)
class _Receipt:
    selected: tuple[Occurrence, ...]
    reservations: tuple[Reservation, ...]


def _selection(rows: tuple[Occurrence, ...]) -> None:
    if not rows:
        raise ValueError("Select at least one available visit.")
    for row in rows:
        if type(row) is not Occurrence or row.status != "available" or type(row.segment) is not Segment:
            raise ValueError("Select only available preview dates.")
        if type(row.need) is not Need or row.need.day != row.segment.day or row.need.minutes is None:
            raise ValueError("A dated request with a known duration is required.")
        if row.need.provider not in (None, row.segment.provider) or row.need.minutes > row.segment.minutes:
            raise ValueError("The visit does not fit this provider window.")
    if len({replace(row.need, day=None) for row in rows}) != 1:
        raise ValueError("Select one resident series with consistent visit requirements.")
    if len({row.need.day for row in rows}) != len(rows):
        raise ValueError("Select each date only once.")


class StandingBook:
    """Share a single book across shifts. Committed minutes survive a transfer."""

    def __init__(
        self, segments: Iterable[Segment], *,
        authorize: Callable[[str, Need, datetime, Segment], bool],
        covered: Callable[[tuple[Segment, ...]], bool] | None = None,
    ):
        self._remaining: dict[date, Segment] = {}
        for segment in segments:
            if type(segment) is not Segment or not segment.confirmed or segment.day in self._remaining:
                raise ValueError("Publish one confirmed window per date.")
            self._remaining[segment.day] = segment
        self._authorize = authorize
        self._covered = covered
        self._lock = Lock()
        self._bookings: dict[tuple[str, str, date, datetime], Reservation] = {}
        self._requests: dict[tuple[str, str], _Receipt] = {}

    @property
    def remaining(self) -> tuple[Segment, ...]:
        """Exact windows to supply to the next preview, including zero minutes when full."""
        with self._lock:
            return tuple(self._remaining[day] for day in sorted(self._remaining))

    @property
    def bookings(self) -> tuple[Reservation, ...]:
        """Trusted snapshot. Recheck visibility and admission before displaying any row."""
        with self._lock:
            return tuple(self._bookings.values())

    def _require(self, actor: str, rows: tuple[Occurrence, ...], admitted: datetime) -> None:
        if any(self._authorize(actor, row.need, admitted, row.segment) is not True for row in rows):
            raise PermissionError("Recheck access, service and eligibility for the selected dates.")

    def _reserve(self, row: Occurrence, admitted: datetime) -> Reservation:
        need = row.need
        window = self._remaining.get(need.day)
        if window != row.segment:
            raise ValueError("Published availability changed. Refresh the preview.")
        if (need.patient, need.reference, need.day, admitted) in self._bookings:
            raise ValueError("This occurrence is already booked.")
        return Reservation(need, admitted, window.provider, window.start, window.start + need.minutes)

    def confirm(
        self, actor: str, occurrences: Iterable[Occurrence], service_start: datetime, key: str,
    ) -> tuple[Reservation, ...]:
        """Confirm every selected occurrence together, or leave all dates unchanged."""
        _references(actor, key)
        if not isinstance(service_start, datetime) or service_start.utcoffset() is None:
            raise ValueError("Supply a service start with a time zone.")
        admitted = service_start.astimezone(timezone.utc)
        rows = tuple(occurrences)
        _selection(rows)
        request = actor, key
        with self._lock:
            self._require(actor, rows, admitted)
            prior = self._requests.get(request)
            if prior is not None:
                if prior.selected != rows or prior.reservations[0].service_start != admitted:
                    raise ValueError("This request key already has different confirmation terms.")
                reservations = prior.reservations
            else:
                reservations = tuple(self._reserve(row, admitted) for row in rows)
            # Later date lookups may have outlived a grant for an earlier date.
            self._require(actor, rows, admitted)
            # Check the entire series against one schedule after all per-visit reads.
            if self._covered is not None:
                if self._covered(tuple(r.segment for r in rows)) is not True:
                    raise PermissionError("Coverage changed. Review the current schedule.")
                # Coverage reads may outlive the facility grant or admission.
                self._require(actor, rows, admitted)
            if prior is None:
                self._commit(request, _Receipt(rows, reservations))
            return reservations

    def _commit(self, request: tuple[str, str], receipt: _Receipt) -> None:
        for booking in receipt.reservations:
            need = booking.need
            segment = self._remaining[need.day]
            self._remaining[need.day] = replace(segment, start=booking.end, minutes=segment.minutes - need.minutes)
            self._bookings[need.patient, need.reference, need.day, booking.service_start] = booking
        self._requests[request] = receipt
