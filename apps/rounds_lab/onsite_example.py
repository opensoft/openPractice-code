"""Simulated clinician work on the original Monday trip, after arrival."""
from dataclasses import dataclass
from uuid import uuid4

from closeout_example import RoundCloseout
from follow_up_example import request as request_follow_up
from open_practice.round_queue import QueueVisit, Slot, preview
from open_practice.rounds_session import Progress, RoundsSession, Visit


def minute(instant):
    return instant.hour * 60 + instant.minute


@dataclass(frozen=True)
class Work:
    visits: tuple[Progress, ...]
    next_slot: Slot | None
    active: Slot | None
    overrun: int
    review: tuple[str, ...] = ()


class OnSite:
    """One clinician grant and one set of appointments. The lab serializes forms."""

    def __init__(self, day, run, trip):
        self.day = day
        self.run = run
        self.available = run.estimate(trip).starts[0]
        self.active = None
        self._actions = {}
        self.contacts = []
        self.closeout = RoundCloseout(self)
        # A single provider's confirmed times do not overlap. Bind each
        # reference to its full calendar record, including the admission.
        self.bookings = {v.start.isoformat(): v for v in run.visits}
        visits = (Visit(ref, v.resident, ready=False) for ref, v in self.bookings.items())
        self.session = RoundsSession(day.rounds.practice, run.visits[0].site, visits,
                                     authorize=self._allowed, readiness=self._ready)

    def covers(self, run):
        return (self.run.segment == run.segment
                and all(v in self.run.visits for v in run.visits)
                and (not self.active or self.bookings[self.active.reference] in run.visits))

    def _allowed(self, actor, practice, site, role, resident):
        if not (role == "clinician" and actor == self.day.clinician.id
                and self.day.authorized(actor, practice, site, self.run.segment)):
            return False
        run = self.day.reviewed_run()
        return self.covers(run) and any(v.resident == resident for v in run.visits)

    def _deadline(self, booked):
        roster = self.day.lab.roster
        period = roster.active_period(booked.practice, booked.organization, booked.site, booked.resident)
        if not booked.within(period):
            return 0
        limits = (period.end, self.day.clinician.expires_at)
        return min((minute(t) if t.date() == booked.start.date() else 0 for t in limits
                    if t and t.date() <= booked.start.date()), default=None)

    def _ready(self, ref):
        # Check again inside session.start, including any delay since booking.
        booked = self.bookings[ref]
        if self.day.readiness.status(booked) is not True:
            return False
        deadline = self._deadline(booked)
        finish = max(0, self.available - minute(booked.start)) + minute(booked.end)
        return deadline is None or finish <= deadline

    def progress(self, visit):
        ref = visit.start.isoformat()
        if self.bookings.get(ref) != visit:
            return "waiting"
        return self.session.progress(ref)

    def _slot(self, visit):
        booked = self.bookings[visit.reference]
        return QueueVisit(visit.reference, minute(booked.start), minute(booked.end),
                          visit.status, visit.ready, self._deadline(booked))

    def _work(self, ready):
        # The calendar can retire one occurrence without removing another
        # appointment for the same resident. Use only the current references.
        run = self.day.reviewed_run()
        visits = tuple(Progress(v.start.isoformat(), v.resident, self.progress(v), ready[v] is True)
                       for v in run.visits)
        practice = self.day.rounds.practice
        if not self.covers(run) or not self.day.authorized(
                self.day.clinician.id, practice, run.visits[0].site, run.segment):
            raise PermissionError
        if self.active:
            return Work(visits, None, self.active, 0)
        plan = preview(self.run.segment, tuple(map(self._slot, visits)), available=self.available)
        slot = plan.slots[0] if plan.slots else None
        if slot and slot.end > self.run.segment.start + self.run.segment.minutes:
            slot = None
        return Work(visits, slot, None, plan.overrun, plan.review)

    def review(self, ready):
        self._actions.clear()
        return self._work(ready)

    def action(self, work, verb, visit=None, proposal=None):
        token = "onsite-" + uuid4().hex
        self._actions[token] = self.day.lab.selection, work, verb, visit, proposal
        return token

    def act(self, token, fields):
        if token not in self._actions:
            raise PermissionError
        selection, work, verb, visit, proposal = self._actions[token]
        ref = visit.reference if visit else None
        self._actions.clear()
        ready = self.day.readiness.statuses(self.day.reviewed_run().visits)
        if selection != self.day.lab.selection or work != self._work(ready):
            raise PermissionError
        actor = self.day.clinician.id
        if not work.active and not self.closeout.pending:
            # The worklist posts all visible selections with each button.
            self.closeout.remember(work, fields)
        if ref is None:
            self.closeout.act(verb, work, fields)
        elif verb == "follow-up":
            request_follow_up(self, work, visit, proposal)
        elif verb == "wrap":
            self.session.wrap(actor, ref)
        elif verb == "skip":
            self.session.skip(actor, ref)
        elif verb == "start" and work.next_slot and ref == work.next_slot.reference:
            self.session.start(actor, ref)
            self.active = work.next_slot
        elif verb == "end" and self.active and self.active.reference == ref:
            self.session.end(actor, ref)
            self.contacts.append(self.active)
            self.available = self.active.end
            self.active = None
        else:
            raise PermissionError
