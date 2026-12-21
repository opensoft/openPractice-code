"""Opt-in synthetic host adapters for reviewed round times and weekly proposals.

The host binds the calendar, dispatch, closed worklist, opaque endpoint keys
and measured intervals. These are never accepted from a public request.
"""

from dataclasses import asdict, dataclass
from datetime import datetime, time, timedelta, timezone
from hashlib import sha256
import json
from zoneinfo import ZoneInfo

from .group_scheduling import Segment, _interval, _references
from .rebalance import RebalanceReview
from .round_reconciliation import reconcile
from .timing_history import Observation


def _fingerprint(value):
    return sha256(json.dumps(value, sort_keys=True, default=datetime.isoformat).encode()).hexdigest()


@dataclass(frozen=True, repr=False)
class ReturnTrip:
    """Host-verified destination and measured drive on the round's local date."""
    destination: str
    period: str
    departed: int
    arrived: int

    def __post_init__(self):
        _references(self.destination, self.period)
        _interval(self.departed, self.arrived)


@dataclass(frozen=True)
class RoundEvents:
    practice: str
    site: str
    segment: Segment
    zone: str
    origin: str
    period: str

    def __post_init__(self):
        _references(self.practice, self.site, self.zone, self.origin, self.period)
        if type(self.segment) is not Segment or not self.segment.confirmed or self.origin == self.site:
            raise ValueError("Select a confirmed round and distinct travel endpoints.")

    def _instant(self, minute):
        zone = ZoneInfo(self.zone)
        local = datetime.combine(self.segment.day, time.min) + timedelta(minutes=minute)
        start = local.replace(tzinfo=zone)
        if start.utcoffset() != start.replace(fold=1).utcoffset():
            raise ValueError("Review ambiguous or missing local times.")
        return start.astimezone(timezone.utc)

    def _sample(self, occurrence, key, start, end, *, plan=None, leg=None):
        _interval(start, end)
        actual = self._instant(start), self._instant(end)
        if actual[1] - actual[0] != timedelta(minutes=end - start):
            raise ValueError("Review a clock change during the measurement.")
        ref = _fingerprint([occurrence, leg or key[0], plan.reference if plan else None])
        return Observation(ref, key, *actual, provider=self.segment.provider, approved=True,
                           planned_start=self._instant(plan.start) if plan else None,
                           planned_end=self._instant(plan.end) if plan else None)

    def record(self, store, actor, dispatch, session, *, bookings, contacts, visit_types, setup,
               return_trip: ReturnTrip | None = None):
        """Record one approved closeout. Leave gaps and any unmeasured return unallocated."""
        store._check(actor, self.practice, "record")
        store._check(actor, self.practice, "approve")
        scope = actor, self.practice, self.site, self.segment

        def sources():
            return dispatch.completed_trip(*scope), session.closed_visits(*scope)

        trip, visits = sources()
        summary = reconcile(self.segment, bookings, contacts)
        if {v.reference: v.status for v in visits} != {v.reference: v.status for v in bookings}:
            raise ValueError("Use the full reconciled calendar for the closed round.")
        if visit_types.keys() != {c.reference for c in contacts}:
            raise ValueError("Supply one approved type per completed contact.")
        if type(setup) is not tuple or len(setup) != 2:
            raise ValueError("Supply measured setup start and end.")
        _interval(*setup)
        if setup[0] < trip.arrived or (contacts and setup[1] > contacts[0].start):
            raise ValueError("Setup must fit between arrival and contact.")
        occurrence = _fingerprint([self.practice, self.site, self.segment.day.isoformat(), self.segment.provider])
        samples = [
            self._sample(occurrence, ("travel", self.origin, self.site, self.period), trip.departed, trip.arrived),
            self._sample(occurrence, ("setup", self.site), *setup),
        ]
        residents = {v.reference: v.resident for v in visits}
        plans = {v.reference: v for v in bookings}
        for contact in contacts:
            deadline = plans[contact.reference].valid_until
            if deadline is not None and contact.end > deadline:
                raise ValueError("Review contact beyond the service or access deadline.")
            key = ("contact", residents[contact.reference], visit_types[contact.reference])
            samples.append(self._sample(occurrence, key, contact.start, contact.end, plan=plans[contact.reference]))

        if return_trip is not None:
            finished = contacts[-1].end if contacts else setup[1]
            if (type(return_trip) is not ReturnTrip or return_trip.destination == self.site
                    or return_trip.departed < finished):
                raise ValueError("Supply a distinct destination and a return after the last measured work.")
            key = ("travel", self.site, return_trip.destination, return_trip.period)
            samples.append(self._sample(occurrence, key, return_trip.departed, return_trip.arrived, leg="return"))

        def recheck():
            if sources() != (trip, visits):
                raise ValueError("Review changed source records.")

        fingerprint = _fingerprint([self.zone, self.segment.start, self.segment.minutes,
                                    [asdict(v) for v in bookings], [asdict(s) for s in samples]])
        store._append(actor, self.practice, samples, receipt=(occurrence, fingerprint), recheck=recheck)
        return summary


@dataclass(frozen=True)
class WeeklyRebalance:
    """The isolated host calls tick on its timer. Share the manual review board.

    This profile uses the same UTC Monday boundary as ReviewedTimings.week.
    The board deduplicates retries of the same calendar and timing revisions.
    """
    board: RebalanceReview
    enabled: bool = False

    def tick(self, actor, now):
        if self.enabled is not True:
            return None
        if not isinstance(now, datetime) or now.utcoffset() is None:
            raise ValueError("Use an offset-aware host clock.")
        day = now.astimezone(timezone.utc).date()
        if day.weekday() == 0:
            return self.board.propose(actor, day, trigger="weekly")
        return None
