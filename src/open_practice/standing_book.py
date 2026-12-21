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
        returned: Callable[[str, Reservation, Segment], bool] | None = None,
    ):
        self._remaining: dict[date, Segment] = {}
        for segment in segments:
            if type(segment) is not Segment or not segment.confirmed or segment.day in self._remaining:
                raise ValueError("Publish one confirmed window per date.")
            self._remaining[segment.day] = segment
        self._authorize = authorize
        self._covered = covered
        self._returned = returned
        self._lock = Lock()
        self._bookings: dict[tuple[str, str, date, datetime], Reservation] = {}
        self._requests: dict[tuple[str, str], _Receipt] = {}
        self._replacements: dict[Reservation, Reservation] = {}

    def snapshot(self) -> tuple[tuple[Segment, ...], tuple[Reservation, ...]]:
        """Return matching windows and commitments for one trusted planning read."""
        with self._lock:
            return self._windows(), tuple(self._bookings.values())

    def queue_if_current(
        self, snapshot: tuple[tuple[Segment, ...], tuple[Reservation, ...]], enqueue: Callable[[], Need],
    ) -> Need:
        """Keep the reviewed capacity and commitments fixed while adding demand.

        Use the same book-before-demand lock order as confirmation. The trusted
        queue callback must not call back into this book or reserve a slot.
        """
        with self._lock:
            if snapshot != (self._windows(), tuple(self._bookings.values())):
                raise PermissionError("Standing visits changed. Review the next round again.")
            return enqueue()

    def _windows(self) -> tuple[Segment, ...]:
        return tuple(self._remaining[day] for day in sorted(self._remaining))

    @property
    def remaining(self) -> tuple[Segment, ...]:
        """Exact windows to supply to the next preview, including zero minutes when full."""
        with self._lock:
            return self._windows()

    @property
    def bookings(self) -> tuple[Reservation, ...]:
        """Trusted snapshot. Recheck visibility and admission before displaying any row."""
        with self._lock:
            return tuple(self._bookings.values())

    def replacement(self, original: Reservation) -> Reservation | None:
        """Trusted lookup only. Verify current access and admission before display."""
        with self._lock:
            return self._replacements.get(original)

    def _require(self, actor: str, rows: tuple[Occurrence, ...], admitted: datetime) -> None:
        if any(self._authorize(actor, row.need, admitted, row.segment) is not True for row in rows):
            raise PermissionError("Recheck access, service and eligibility for the selected dates.")

    def _recheck(self, actor: str, rows: tuple[Occurrence, ...], admitted: datetime) -> None:
        # Later date lookups may have outlived a grant for an earlier date.
        self._require(actor, rows, admitted)
        if self._covered is not None:
            if self._covered(tuple(r.segment for r in rows)) is not True:
                raise PermissionError("Coverage changed. Review the current schedule.")
            # Coverage reads may outlive the facility grant or admission.
            self._require(actor, rows, admitted)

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
            self._recheck(actor, rows, admitted)
            if prior is None:
                for booking in reservations:
                    self._commit(booking)
                self._requests[request] = _Receipt(rows, reservations)
            return reservations

    def _commit(self, booking: Reservation) -> None:
        need = booking.need
        segment = self._remaining[need.day]
        self._remaining[need.day] = replace(segment, start=booking.end, minutes=segment.minutes - need.minutes)
        self._bookings[need.patient, need.reference, need.day, booking.service_start] = booking

    def _require_returned(self, actor: str, original: Reservation, segment: Segment) -> None:
        if self._returned is None or self._returned(actor, original, segment) is not True:
            raise PermissionError("Check current access and the returned visit before rebooking.")

    def _check_dates(self, original: Reservation, day: date, min_days: int) -> None:
        if original in self._replacements:
            raise ValueError("This visit already has a replacement.")
        if day <= original.need.day:
            raise ValueError("Choose a later published date.")
        # The missed visit did not deliver care. Protect all other commitments,
        # including different visit types on either side of the proposed date.
        for booked in self._bookings.values():
            if booked == original or booked.need.patient != original.need.patient:
                continue
            if abs((day - booked.need.day).days) < min_days:
                raise ValueError("The replacement is too close to another booked visit.")

    def rebook(
        self, actor: str, original: Reservation, segment: Segment, *, min_days: int = 1,
    ) -> Reservation:
        """Replace one returned visit, retaining its original reservation and admission.

        The returned callback must verify current queue status and access without
        re-entering this book. Reject repeats even if another shift proposes them.
        """
        _references(actor)
        if type(min_days) is not int or min_days < 1:
            raise ValueError("Choose positive whole days for visit spacing.")
        if type(original) is not Reservation or type(segment) is not Segment or not segment.confirmed:
            raise ValueError("Select a booked visit and a confirmed replacement window.")
        with self._lock:
            if original not in self._bookings.values():
                raise ValueError("Select an original reservation from this book.")
            self._require_returned(actor, original, segment)
            rows = (Occurrence(replace(original.need, day=segment.day), "available", "", segment),)
            _selection(rows)
            self._require(actor, rows, original.service_start)
            self._check_dates(original, segment.day, min_days)
            booking = self._reserve(rows[0], original.service_start)
            self._recheck(actor, rows, original.service_start)
            self._require_returned(actor, original, segment)
            # Queue lookup may outlive the current coverage, grant or admission.
            self._recheck(actor, rows, original.service_start)
            self._commit(booking)
            self._replacements[original] = booking
            return booking
