"""Read-only time accounting for one synthetic round or closeout preview.

The trusted adapter supplies final visit dispositions and completed contacts.
All intervals are half-open, in whole minutes on the segment's local date.
Readiness and scheduling deadlines do not rewrite historical contact time.
"""

from dataclasses import dataclass

from .group_scheduling import Segment, _interval, _references
from .round_queue import QueueVisit, Slot, _validate as _validate_bookings


@dataclass(frozen=True, slots=True)
class Summary:
    booked_minutes: int
    contact_minutes: int
    returned_minutes: int
    overrun: int
    gap_minutes: int


def _contact_minutes(bookings: tuple[QueueVisit, ...], contacts: tuple[Slot, ...]) -> int:
    if type(contacts) is not tuple:
        raise ValueError("Supply a tuple of completed contacts in actual order.")
    expected = {v.reference: v.start for v in bookings if v.status in ("seen", "wrapped")}
    minutes = 0
    previous_end = 0
    for contact in contacts:
        if type(contact) is not Slot:
            raise ValueError("Supply a completed slot for each contact.")
        _references(contact.reference)
        _interval(contact.start, contact.end)
        booked_start = expected.pop(contact.reference, None)
        if booked_start is None:
            raise ValueError("A contact must match one distinct seen or wrapped visit.")
        if contact.start < booked_start or contact.start < previous_end:
            raise ValueError("Contacts must be chronological, nonoverlapping and no earlier than booked.")
        minutes += contact.end - contact.start
        previous_end = contact.end
    if expected:
        raise ValueError("A seen or wrapped visit is missing its completed contact.")
    return minutes


def reconcile(segment: Segment, bookings: tuple[QueueVisit, ...], contacts: tuple[Slot, ...]) -> Summary:
    """Compare the full original schedule with the actual sequence of contacts.

    A resident seen after a skip may appear later in the contact sequence.
    Queued visits retain their booked duration as returned demand. Gaps exclude
    time before the first and after the last contact. A late finish counts as
    overrun without extending the confirmed patient window.
    """
    _validate_bookings(segment, bookings)
    if any(v.status not in ("seen", "wrapped", "queued") for v in bookings):
        raise ValueError("Reconcile only seen, wrapped or queued visits.")

    spent = _contact_minutes(bookings, contacts)
    overrun = gaps = 0
    if contacts:
        finish = contacts[-1].end
        overrun = max(0, finish - (segment.start + segment.minutes))
        gaps = finish - contacts[0].start - spent
    return Summary(
        booked_minutes=sum(v.end - v.start for v in bookings),
        contact_minutes=spent,
        returned_minutes=sum(v.end - v.start for v in bookings if v.status == "queued"),
        overrun=overrun,
        gap_minutes=gaps,
    )
