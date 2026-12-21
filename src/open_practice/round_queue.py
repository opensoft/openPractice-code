"""Read-only preview of one clinician's remaining synthetic rounds visits.

The trusted caller supplies the complete booking snapshot for one confirmed
patient segment, in booked order. All minutes are offsets from local midnight
on the same unambiguous date. The preview never modifies a booking or status.
"""

from dataclasses import dataclass

from .group_scheduling import Segment, _interval, _minutes, _references


_PENDING = ("waiting", "skipped")
_STATUSES = _PENDING + ("seen", "wrapped", "queued", "in_contact")


@dataclass(frozen=True, slots=True)
class QueueVisit:
    reference: str
    start: int
    end: int
    status: str
    ready: bool

    def __post_init__(self):
        _references(self.reference, self.status)
        _interval(self.start, self.end)
        if self.status not in _STATUSES:
            raise ValueError("Unknown visit status.")
        if type(self.ready) is not bool:
            raise ValueError("Supply explicit readiness for each visit.")


@dataclass(frozen=True, slots=True)
class Slot:
    reference: str
    start: int
    end: int


@dataclass(frozen=True, slots=True)
class Plan:
    slots: tuple[Slot, ...]
    waiting: tuple[str, ...]
    overrun: int


def _validate(segment: Segment, visits: tuple[QueueVisit, ...]) -> None:
    if type(segment) is not Segment or not segment.confirmed:
        raise ValueError("Supply a confirmed patient segment.")
    if type(visits) is not tuple or not visits:
        raise ValueError("Supply a nonempty tuple of booked visits.")
    previous_end = segment.start
    references = set()
    for visit in visits:
        if type(visit) is not QueueVisit or visit.reference in references:
            raise ValueError("Supply booked visits with unique references.")
        if visit.start < previous_end or visit.end > segment.start + segment.minutes:
            raise ValueError("Use ordered, nonoverlapping bookings within the segment.")
        if visit.status == "in_contact":
            raise ValueError("Preview the queue only between contacts.")
        previous_end = visit.end
        references.add(visit.reference)


def preview(segment: Segment, visits: tuple[QueueVisit, ...], *, available: int) -> Plan:
    """Project ready visits from arrival plus setup or the last contact end.

    Ready skipped visits return in original order. Keep full durations and
    never start early. Overrun measures minutes from the segment end to a
    later projected finish, even past midnight. It is zero when there are no
    ready visits left. The return trip and buffer remain reserved.
    """
    _minutes(available, 0)
    _validate(segment, visits)
    slots, waiting = [], []
    cursor = available
    for visit in visits:
        if visit.status not in _PENDING:
            continue
        if not visit.ready:
            waiting.append(visit.reference)
            continue
        start = max(cursor, visit.start)
        cursor = start + (visit.end - visit.start)
        slots.append(Slot(visit.reference, start, cursor))
    overrun = max(0, cursor - (segment.start + segment.minutes)) if slots else 0
    return Plan(tuple(slots), tuple(waiting), overrun)
