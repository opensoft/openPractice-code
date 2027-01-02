"""Practice-local group scheduling for the synthetic portal.

A schedule belongs to one practice and one local time zone. A trusted adapter
supplies visit lengths, service requirements, eligible windows and per-subject
operation checks. Pass trusted objects, never client-supplied booking terms.
Windows use half-open minute intervals on a single unambiguous local date.
The lock covers this instance only. There are no durable or external writes.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from threading import Lock
from typing import Callable, Iterable
from uuid import uuid4


def _references(*values: str) -> None:
    if any(not isinstance(value, str) or not value or value != value.strip() for value in values):
        raise ValueError("Expected a nonempty reference without surrounding whitespace.")


def _minutes(value: int, minimum: int = 1) -> None:
    if type(value) is not int or not minimum <= value <= 1440:
        raise ValueError("Expected whole minutes within one day.")


def _date(value: date) -> None:
    if type(value) is not date:
        raise ValueError("Expected a local calendar date.")


def _interval(start: int, end: int) -> None:
    _minutes(start, 0)
    _minutes(end)
    if start >= end:
        raise ValueError("End must follow start.")


@dataclass(frozen=True)
class Visit:
    patient: str
    minutes: int
    visit_type: str = "standard"
    resources: tuple[str, ...] = ()

    def __post_init__(self):
        if not isinstance(self.resources, tuple):
            raise ValueError("Use a tuple of required resource references.")
        _references(self.patient, self.visit_type, *self.resources)
        _minutes(self.minutes)


@dataclass(frozen=True)
class Window:
    day: date
    site: str
    provider: str
    start: int
    end: int
    visit_types: tuple[str, ...] = ("standard",)
    resources: tuple[str, ...] = ()

    def __post_init__(self):
        _date(self.day)
        _interval(self.start, self.end)
        if not isinstance(self.visit_types, tuple) or not isinstance(self.resources, tuple):
            raise ValueError("Use tuples of visit types and available resources.")
        _references(self.site, self.provider, *self.visit_types, *self.resources)


@dataclass(frozen=True)
class Block:
    practice: str
    actor: str
    day: date
    site: str
    provider: str
    start: int
    visits: tuple[Visit, ...]

    @property
    def end(self) -> int:
        return self.start + sum(visit.minutes for visit in self.visits)

    def slots(self):
        start = self.start
        for visit in self.visits:
            end = start + visit.minutes
            yield visit, start, end
            start = end


@dataclass(frozen=True)
class Appointment:
    reference: str
    group: str
    day: date
    site: str
    provider: str
    patient: str
    start: int
    end: int
    visit_type: str
    resources: tuple[str, ...]
    cancelled: bool = False
    revision: int = 0


@dataclass(frozen=True)
class MoveBlock(Block):
    """A replacement proposal tied to the exact appointments seen at preview."""

    originals: tuple[Appointment, ...]

    def changes_slots(self) -> bool:
        return any(
            (self.day, self.provider, start) != (old.day, old.provider, old.start)
            for old, (_, start, _) in zip(self.originals, self.slots())
        )


def _original_visits(originals: tuple[Appointment, ...]) -> tuple[Visit, ...]:
    return tuple(Visit(a.patient, a.end - a.start, a.visit_type, a.resources) for a in originals)


def _appointments_for(block: Block) -> tuple[Appointment, ...]:
    if isinstance(block, MoveBlock):
        return tuple(
            replace(old, day=block.day, provider=block.provider, start=start, end=end,
                    revision=old.revision + 1)
            for old, (_, start, end) in zip(block.originals, block.slots())
        )
    group = uuid4().hex
    return tuple(
        Appointment(uuid4().hex, group, block.day, block.site, block.provider,
                    visit.patient, start, end, visit.visit_type, visit.resources)
        for visit, start, end in block.slots()
    )


@dataclass(frozen=True)
class Need:
    """One distinct resident need. A date restricts the occurrence to that day."""

    patient: str
    reference: str
    minutes: int | None = None
    day: date | None = None
    provider: str | None = None

    def __post_init__(self):
        _references(self.patient, self.reference)
        if self.minutes is not None:
            _minutes(self.minutes)
        if self.day is not None:
            _date(self.day)
        if self.provider is not None:
            _references(self.provider)

    def recurring(self, *, every_days: int, count: int) -> tuple[Need, ...]:
        """Expand a finite series, including the first occurrence."""
        if self.day is None or type(every_days) is not int or every_days < 1:
            raise ValueError("Choose a start day and positive whole-day spacing.")
        if type(count) is not int or count < 1 or (count - 1) * every_days > (date.max - self.day).days:
            raise ValueError("Choose a positive count within the supported calendar.")
        return tuple(replace(self, day=self.day + timedelta(days=i * every_days)) for i in range(count))


@dataclass(frozen=True)
class Segment:
    """One eligible provider's usable patient minutes after travel and overhead."""

    day: date
    provider: str
    minutes: int
    mode: str = "fixed"
    confirmed: bool = False
    start: int = 0

    def __post_init__(self):
        _date(self.day)
        _references(self.provider)
        _minutes(self.minutes, 0)
        _minutes(self.start, 0)
        if self.start + self.minutes > 1440:
            raise ValueError("Segment crosses midnight.")
        if self.mode not in ("fixed", "flexible", "on-demand") or type(self.confirmed) is not bool:
            raise ValueError("Invalid rounds mode or coverage confirmation.")


@dataclass(frozen=True)
class RoundsPlan:
    assigned: tuple[tuple[Need, Segment], ...]
    pending: tuple[Need, ...]


def _search_dates(day: date | None, through: date | None) -> tuple[date, date]:
    if day is not None:
        _date(day)
    if through is not None:
        _date(through)
        if day is None or day > through:
            raise ValueError("Invalid date range.")
    return day or date.min, through or day or date.max


@dataclass(frozen=True)
class _Search:
    day: date | None
    through: date | None
    provider: str | None
    earliest: int
    latest: int
    step: int
    first_patient: str | None = None

    def order(self, visits: tuple[Visit, ...]) -> tuple[Visit, ...]:
        if self.first_patient is None:
            return visits
        _references(self.first_patient)
        for index, visit in enumerate(visits):
            if visit.patient == self.first_patient:
                return (visit, *visits[:index], *visits[index + 1:])
        raise ValueError("Choose the first patient from the selected visits.")

    def bounds(self) -> tuple[date, date]:
        _interval(self.earliest, self.latest)
        _minutes(self.step)
        if self.provider is not None:
            _references(self.provider)
        return _search_dates(self.day, self.through)


def _candidate_starts(windows: list[Window], first_minutes: int, latest_start: int, step: int) -> set[int]:
    starts = set()
    for window in windows:
        last_start = min(window.end - first_minutes, latest_start)
        starts.update(range(window.start, last_start + 1, step))
    return starts


def _rounds_capacity(segments: Iterable[Segment]) -> list[Segment]:
    capacity = sorted(
        (s for s in segments if s.mode != "on-demand" or s.confirmed),
        key=lambda s: (s.day, s.start, s.provider),
    )
    last_end = {}
    for segment in capacity:
        key = (segment.day, segment.provider)
        if last_end.get(key, 0) > segment.start and segment.minutes:
            raise ValueError("Provider segments overlap.")
        last_end[key] = max(last_end.get(key, 0), segment.start + segment.minutes)
    return capacity


class GroupSchedule:
    """One shared instance per practice. Callbacks must not mutate the schedule.

    authorize(actor, site, patient) resolves current subject grants. eligible,
    when supplied, checks individual visit restrictions for a given window
    and exact start minute. Availability can change before confirmation.
    """

    def __init__(
        self, practice: str, *,
        authorize: Callable[[str, str, str], bool],
        windows: Callable[[], Iterable[Window]],
        eligible: Callable[[Window, Visit, int], bool] | None = None,
        service_start: Callable[[str, str], datetime | None] | None = None,
    ):
        _references(practice)
        self._practice = practice
        self._authorize = authorize
        self._windows = windows
        self._eligible = eligible
        self._service_start = service_start
        self._lock = Lock()
        self._appointments: dict[str, Appointment] = {}
        self._bookings: dict[tuple[str, str], tuple[Block, tuple[Appointment, ...]]] = {}
        self._needs: dict[tuple[str, datetime | None, str, str, date | None], Need] = {}

    def _check_family(self, actor: str, site: str, visits: tuple[Visit, ...]) -> None:
        _references(actor, site)
        if not isinstance(visits, tuple) or not visits or any(not isinstance(v, Visit) for v in visits):
            raise ValueError("Select at least one visit.")
        if len({v.patient for v in visits}) != len(visits):
            raise ValueError("Select each patient once.")
        if any(self._authorize(actor, site, v.patient) is not True for v in visits):
            raise PermissionError("Cannot schedule the full selection.")

    def _site_windows(self, site: str) -> dict[tuple[date, str], list[Window]]:
        grouped = {}
        for window in self._windows():
            if window.site == site:
                grouped.setdefault((window.day, window.provider), []).append(window)
        return grouped

    def _conflicts(self, block: Block, visit: Visit, start: int, end: int, excluded: set[str]) -> bool:
        for appt in self._appointments.values():
            if (appt.reference in excluded or appt.cancelled or appt.day != block.day
                    or appt.start >= end or appt.end <= start):
                continue
            if (appt.provider == block.provider or appt.patient == visit.patient
                    or not set(appt.resources).isdisjoint(visit.resources)):
                return True
        return False

    def _available(self, block: Block, windows: list[Window]) -> bool:
        # Each visit must fit a single eligible window for the same day, site
        # and provider. Adjacent visits may require different types or resources.
        excluded = {a.reference for a in block.originals} if isinstance(block, MoveBlock) else set()
        for visit, start, end in block.slots():
            if not any(
                window.start <= start and end <= window.end
                and visit.visit_type in window.visit_types
                and set(visit.resources).issubset(window.resources)
                and (self._eligible is None or self._eligible(window, visit, start) is True)
                for window in windows
            ):
                return False
            if self._conflicts(block, visit, start, end, excluded):
                return False
        return True

    def _originals(self, actor: str, refs: tuple[str, ...]) -> tuple[Appointment, ...]:
        _references(actor, *refs)
        if not refs or len(set(refs)) != len(refs):
            raise ValueError("Select one or more distinct appointments.")
        selected = []
        for ref in refs:
            appointment = self._appointments.get(ref)
            if appointment is None or self._authorize(actor, appointment.site, appointment.patient) is not True:
                raise PermissionError("Cannot move the full selection.")
            selected.append(appointment)
        if any(a.cancelled or a.group != selected[0].group for a in selected):
            raise ValueError("Select active appointments from a single family booking.")
        return tuple(selected)

    def _check_move(self, block: MoveBlock) -> None:
        if not isinstance(block.originals, tuple) or any(not isinstance(a, Appointment) for a in block.originals):
            raise ValueError("Invalid original appointments.")
        current = self._originals(block.actor, tuple(a.reference for a in block.originals))
        if current != block.originals:
            raise ValueError("The original appointments changed. Search again.")
        if block.site != current[0].site or block.visits != _original_visits(current):
            raise ValueError("Keep the original site, patients and visit requirements.")
        if not block.changes_slots():
            raise ValueError("Choose a different time or provider.")

    def move_options(
        self, actor: str, references: Iterable[str], *,
        day: date | None = None, through: date | None = None, provider: str | None = None,
        earliest: int = 0, latest: int = 1440, step: int = 15,
    ) -> tuple[Block, ...]:
        """Preview an ordered subset of one booking. Confirm the chosen block with a fresh key."""
        refs = tuple(references)
        search = _Search(day, through, provider, earliest, latest, step)
        with self._lock:
            originals = self._originals(actor, refs)
            return self._options(actor, originals[0].site, _original_visits(originals), search, originals)

    def family_options(
        self, actor: str, site: str, visits: Iterable[Visit], *,
        day: date | None = None, through: date | None = None, provider: str | None = None,
        earliest: int = 0, latest: int = 1440, step: int = 15,
        first_patient: str | None = None,
    ) -> tuple[Block, ...]:
        """Search one day, an inclusive range, or all windows in the chosen visit order.

        A selected patient can go first. The other visits retain their relative order.
        """
        visits = tuple(visits)
        search = _Search(day, through, provider, earliest, latest, step, first_patient)
        with self._lock:
            return self._options(actor, site, visits, search)

    def _options(
        self, actor: str, site: str, visits: tuple[Visit, ...], search: _Search,
        originals: tuple[Appointment, ...] = (),
    ) -> tuple[Block, ...]:
        first_day, last_day = search.bounds()
        self._check_family(actor, site, visits)
        visits = search.order(visits)
        duration = sum(v.minutes for v in visits)
        options = []
        for (local_day, clinician), windows in self._site_windows(site).items():
            if search.provider is not None and clinician != search.provider:
                continue
            if not first_day <= local_day <= last_day:
                continue
            starts = _candidate_starts(windows, visits[0].minutes, search.latest - duration, search.step)
            for start in starts:
                args = self._practice, actor, local_day, site, clinician, start, visits
                block = MoveBlock(*args, originals) if originals else Block(*args)
                if self._offer(block, search.earliest, windows):
                    options.append(block)
        # Window and eligibility lookups may outlive a grant for a new or moved visit.
        self._check_family(actor, site, visits)
        return tuple(sorted(options, key=lambda b: (b.day, b.start, b.provider)))

    def _offer(self, block: Block, earliest: int, windows: list[Window]) -> bool:
        if isinstance(block, MoveBlock) and not block.changes_slots():
            return False
        return block.start >= earliest and self._available(block, windows)

    def confirm(self, actor: str, block: Block, key: str) -> tuple[Appointment, ...]:
        """Recheck the whole selection in one critical section before recording it."""
        _references(key)
        if actor != block.actor or block.practice != self._practice:
            raise PermissionError("This selection belongs to another account or practice.")
        _date(block.day)
        _minutes(block.start, 0)
        with self._lock:
            self._check_family(actor, block.site, block.visits)
            request = (actor, key)
            if request in self._bookings:
                original, recorded = self._bookings[request]
                if original != block:
                    raise ValueError("This request key was already used for another selection.")
                # A move receipt is immutable even if a later move changed the booking.
                if isinstance(original, MoveBlock):
                    return recorded
                return tuple(self._appointments[a.reference] for a in recorded)
            if isinstance(block, MoveBlock):
                self._check_move(block)
            windows = self._site_windows(block.site).get((block.day, block.provider), [])
            if not self._available(block, windows):
                raise ValueError("The complete block is unavailable. Search again.")
            appointments = _appointments_for(block)
            # Availability lookups may outlive a grant checked at entry.
            self._check_family(actor, block.site, block.visits)
            self._appointments.update((a.reference, a) for a in appointments)
            self._bookings[request] = (block, appointments)
            return appointments

    def current_appointment(self, actor: str, reference: str) -> Appointment:
        """Return the current revision to an authorized actor, including cancellation."""
        _references(actor, reference)
        with self._lock:
            visit = self._appointments.get(reference)
            if visit is None or self._authorize(actor, visit.site, visit.patient) is not True:
                raise PermissionError("Cannot read this appointment.")
            return visit

    def patient_appointments(self, actor: str, site: str, patient: str,
                             references: Iterable[str]) -> tuple[Appointment, ...]:
        """Read one patient's referenced visits together, including moves and cancellations."""
        if isinstance(references, str):
            raise ValueError("Provide a collection of appointment references.")
        refs = tuple(references)
        _references(actor, site, patient, *refs)
        if len(set(refs)) != len(refs):
            raise ValueError("Select each appointment once.")
        with self._lock:
            if self._authorize(actor, site, patient) is not True:
                raise PermissionError("Cannot read these appointments.")
            visits = []
            for reference in refs:
                visit = self._appointments.get(reference)
                if visit is None or (visit.site, visit.patient) != (site, patient):
                    raise PermissionError("Cannot read these appointments.")
                visits.append(visit)
            return tuple(visits)

    def cancel(self, actor: str, reference: str) -> Appointment:
        """Release only this individual slot and preserve the original visit."""
        _references(actor, reference)
        with self._lock:
            appointment = self._appointments.get(reference)
            if appointment is None or self._authorize(actor, appointment.site, appointment.patient) is not True:
                raise PermissionError("Cannot cancel this appointment.")
            self._appointments[reference] = replace(appointment, cancelled=True)
            return self._appointments[reference]

    def _visible(self, actor: str, site: str) -> tuple[Need, ...]:
        return tuple(
            need for (location, admitted, *_), need in self._needs.items()
            if location == site and self._authorize(actor, site, need.patient) is True
            and (self._service_start is None or self._service_start(site, need.patient) == admitted)
        )

    def demand(self, actor: str, site: str) -> tuple[Need, ...]:
        """Show only outstanding requests still in the actor's authorized roster."""
        _references(actor, site)
        with self._lock:
            return self._visible(actor, site)

    def _check_demand(self, actor, site, staged):
        # Check every service interval first. A lookup may have outlived a grant.
        if self._service_start is not None:
            for _, admitted, patient, *_ in staged:
                if self._service_start(site, patient) != admitted:
                    raise PermissionError("Service period changed. Refresh the roster.")
        if any(self._authorize(actor, site, need.patient) is not True for need in staged.values()):
            raise PermissionError("Cannot request these visits.")

    @staticmethod
    def _combine_need(prior: Need | None, need: Need) -> Need:
        if prior is None or prior == need:
            return need
        if prior.provider != need.provider or (
            prior.minutes is not None and need.minutes not in (None, prior.minutes)
        ):
            raise ValueError("Conflicting request details require review.")
        return prior if prior.minutes is not None else need

    def add_to_rounds(self, actor: str, site: str, needs: Iterable[Need]) -> tuple[Need, ...]:
        """Submit a batch, preserving distinct needs and an unresolved time estimate."""
        _references(actor, site)
        batch = tuple(needs)
        with self._lock:
            staged = {}
            for need in batch:
                if self._authorize(actor, site, need.patient) is not True:
                    raise PermissionError("Cannot request these visits.")
                # A return to the same site must never reactivate prior demand.
                admitted = self._service_start(site, need.patient) if self._service_start else None
                if self._service_start is not None and admitted is None:
                    raise PermissionError("No active service period for this request.")
                key = (site, admitted, need.patient, need.reference, need.day)
                prior = staged.get(key, self._needs.get(key))
                staged[key] = self._combine_need(prior, need)
            self._check_demand(actor, site, staged)
            self._needs.update(staged)
            return self._visible(actor, site)

    def request_follow_up(
        self, actor: str, site: str, need: Need, *, service_start: datetime, authorize: Callable[[], bool],
        min_days: int = 1, current: Callable[[], bool] | None = None,
    ) -> Need:
        """Request one dated visit without reserving a calendar slot.

        The trusted adapter supplies the source reference and clinician check.
        For a timed visit, current must verify both clinician authority and the
        entire interval in the active admission. Callbacks must not re-enter.
        """
        _references(actor, site)
        if type(min_days) is not int or min_days < 1:
            raise ValueError("Choose positive whole days for visit spacing.")
        if type(need) is not Need or need.day is None or need.minutes is None:
            raise ValueError("A follow-up requires a date and a known visit duration.")
        if self._service_start is None or not isinstance(service_start, datetime):
            raise PermissionError("An active service period is required for a follow-up.")
        scope = site, service_start, need.patient
        key = (*scope, need.reference, need.day)
        staged = {key: need}
        with self._lock:
            self._check_demand(actor, site, staged)
            if not callable(authorize) or authorize() is not True:
                raise PermissionError("Clinician access is required for a follow-up.")
            # The clinician lookup may outlive either the admission or scheduling grant.
            self._check_demand(actor, site, staged)
            existing = self._needs.get(key)
            if existing != need:
                self._check_spacing(scope, need, min_days)
            # A timed adapter supplies a combined final check instead of repeating
            # the clinician lookup. No start-only roster read may follow it.
            if current is None and authorize() is not True:
                raise PermissionError("Review the clinician and resident service period.")
            self._check_demand(actor, site, staged)
            if current is not None and current() is not True:
                raise PermissionError("Review the proposed visit and current service period.")
            return self._needs.setdefault(key, need)

    def _check_spacing(self, scope, need: Need, min_days: int) -> None:
        for identity, prior in self._needs.items():
            if identity[:3] != scope:
                continue
            if prior.reference == need.reference:
                raise ValueError("This visit already has a follow-up request.")
            if prior.day is not None and abs((prior.day - need.day).days) < min_days:
                raise ValueError("Another dated request is too close to this visit.")

    def plan_rounds(self, actor: str, site: str, segments: Iterable[Segment], *,
                    eligible: Callable[[Need, Segment, int, int], bool] | None = None,
                    retry_busy: Callable[[Need], bool] | None = None) -> RoundsPlan:
        """Preview first-fit allocation of visible demand into prequalified capacity.

        Keep the queue unchanged. Treat each fixed or flexible segment's supplied
        minutes as its current approved limit. On-demand time needs confirmation.
        retry_busy identifies transient patient conflicts. Try other residents
        first, then search remaining patient minutes without consuming travel.
        """
        capacity = _rounds_capacity(segments)
        demand = self.demand(actor, site)
        # Reserve constrained opportunities before filling from undated requests.
        pending = dict.fromkeys(sorted(demand, key=lambda n: (n.day is None, n.provider is None)))
        assigned = []
        resident_slots: dict[tuple[date, str], list[tuple[int, int]]] = {}
        for segment in capacity:
            cursor = segment.start
            stop = segment.start + segment.minutes
            candidates = deque(pending)
            deferred = []
            while cursor < stop and (candidates or (retry_busy is not None and deferred)):
                if not candidates:
                    # No one fits right now. The end of this segment bounds every retry.
                    cursor += 1
                    candidates.extend(deferred)
                    deferred.clear()
                need = candidates.popleft()
                if (need.minutes is None or cursor + need.minutes > stop
                        or need.day not in (None, segment.day)
                        or need.provider not in (None, segment.provider)):
                    continue
                end = cursor + need.minutes
                if eligible is not None and not eligible(need, segment, cursor, end):
                    if retry_busy is not None and retry_busy(need):
                        deferred.append(need)
                    continue
                busy = resident_slots.setdefault((segment.day, need.patient), [])
                if any(cursor < prior_end and end > prior_start for prior_start, prior_end in busy):
                    deferred.append(need)
                    continue
                assigned.append((need, segment))
                del pending[need]
                busy.append((cursor, end))
                cursor = end
                # A resident conflict may clear as the start time advances.
                candidates.extendleft(reversed(deferred))
                deferred.clear()
        return RoundsPlan(tuple(assigned), tuple(pending))
