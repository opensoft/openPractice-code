"""Read-only alternatives for a missed or completed visit in a synthetic standing book.

The adapter verifies the outcome, supplies the site's full booking history and
only active, published windows, and checks service, grants and coverage again
at confirmation. This preview neither frees the original nor reserves a slot.
"""

from datetime import date, datetime

from .group_scheduling import Need, Segment, _interval, _references
from .recurring_rounds import _positive, _too_close
from .standing_book import Reservation


def _validate(booking: Reservation) -> None:
    if type(booking) is not Reservation or type(booking.need) is not Need:
        raise ValueError("Supply standing reservations.")
    _references(booking.provider)
    _interval(booking.start, booking.end)
    if not isinstance(booking.service_start, datetime) or booking.service_start.utcoffset() is None:
        raise ValueError("Each reservation requires an admission time with a time zone.")
    need = booking.need
    if need.day is None or need.minutes != booking.end - booking.start:
        raise ValueError("Supply a dated reservation with its full booked duration.")
    if need.provider not in (None, booking.provider):
        raise ValueError("The reservation must respect the required clinician.")


def _commitments(bookings: tuple[Reservation, ...]) -> dict[date, Reservation]:
    """Check one clinician per date and index the end of each day's commitments."""
    occurrences = set()
    for booking in bookings:
        _validate(booking)
        need = booking.need
        key = need.patient, need.reference, need.day, booking.service_start
        if key in occurrences:
            raise ValueError("Supply each booked occurrence only once.")
        occurrences.add(key)

    last = {}
    for booking in sorted(bookings, key=lambda b: (b.need.day, b.start)):
        prior = last.get(booking.need.day)
        if prior and (booking.provider != prior.provider or booking.start < prior.end):
            raise ValueError("Supply nonoverlapping visits with one clinician per date.")
        last[booking.need.day] = booking
    return last


def _check_window(window: Segment, dates: set[date], last: dict[date, Reservation]) -> None:
    if type(window) is not Segment or window.day in dates:
        raise ValueError("Supply one remaining segment per published date.")
    prior = last.get(window.day)
    if prior and (window.provider != prior.provider or window.start < prior.end):
        raise ValueError("Remaining capacity must follow all existing visits for that clinician.")


def options(
    original: Reservation, remaining: tuple[Segment, ...], bookings: tuple[Reservation, ...], *,
    min_days: int = 1,
) -> tuple[Segment, ...]:
    """Return independent later choices, preserving each exact net window.

    Keep at least min_days from all other bookings for this resident, even
    under different references. The missed original only sets the lower date bound.
    A clinician is required only when specified on the original need.
    """
    _positive(min_days)
    if type(remaining) is not tuple or type(bookings) is not tuple:
        raise ValueError("Supply tuples of remaining windows and standing reservations.")
    _validate(original)
    last = _commitments(bookings)
    if original not in bookings:
        raise ValueError("The exact returned reservation must still be in the standing book.")

    need = original.need
    existing = sorted({b.need.day for b in bookings if b.need.patient == need.patient and b != original})
    dates = set()
    choices = []
    for window in remaining:
        _check_window(window, dates, last)
        dates.add(window.day)
        if not window.confirmed or window.day <= need.day:
            continue
        if window.minutes < need.minutes or need.provider not in (None, window.provider):
            continue
        if not _too_close(window.day, None, existing, min_days):
            choices.append(window)
    return tuple(sorted(choices, key=lambda window: window.day))


def follow_up_options(
    original: Reservation, remaining: tuple[Segment, ...], bookings: tuple[Reservation, ...], *,
    requested: tuple[Need, ...] = (), min_days: int = 1,
) -> tuple[Segment, ...]:
    """Find a full repeat visit with the clinician who saw this resident.

    The adapter supplies the seen booking and current demand. Only dated
    requests for this resident constrain spacing, regardless of visit type.
    """
    if type(requested) is not tuple or any(type(need) is not Need for need in requested):
        raise ValueError("Supply a tuple of current visit requests.")
    choices = options(original, remaining, bookings, min_days=min_days)
    pending = sorted({need.day for need in requested
                      if need.patient == original.need.patient and need.day is not None})
    # The completed visit counts toward spacing as well as the other bookings.
    return tuple(window for window in choices if window.provider == original.provider
                 and not _too_close(window.day, original.need.day, pending, min_days))
