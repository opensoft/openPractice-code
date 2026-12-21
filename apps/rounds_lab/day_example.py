"""Day-of progress for confirmed visits on Willow Court's first Monday."""
from dataclasses import dataclass
from uuid import uuid4

from open_practice.group_scheduling import Segment
from open_practice.patient_portal.facility_calendar import CalendarVisit
from open_practice.patient_portal.visit_readiness import VisitReadiness
from open_practice.round_arrival import forecast
from open_practice.round_dispatch import RoundDispatch
from cover_example import OPTIONS
from onsite_example import OnSite, minute
from rebook_example import Rebooking
from published_example import SITE

STAFF_DAY = "round-departures"
SITE_DAY = "round-arrivals"
OPEN_DAY = "monday-progress"


@dataclass(frozen=True)
class Run:
    segment: Segment
    outbound: int
    visits: tuple[CalendarVisit, ...]

    def estimate(self, trip):
        times = tuple((minute(v.start), minute(v.end)) for v in self.visits)
        return forecast(self.segment, times, outbound=self.outbound,
                        departed=trip.departed if trip else None,
                        arrived=trip.arrived if trip else None)


class RoundDay:
    def __init__(self, lab, clinician):
        self.lab = lab
        self.rounds = lab.standing
        # This one staff grant is assigned to Dr. Lee, never a substitute.
        self.clinician = clinician
        self.onsite = None
        self.readiness = VisitReadiness(lab.store, lab.roster, self._visits, progress=self.progress)
        self.rebooking = Rebooking(self)
        self.dispatch = RoundDispatch(self.rounds.practice, SITE, authorize=self.authorized)
        self._review = None
        self._actions = {}
        self.started = False

    def _access(self, staff):
        if staff:
            return self.lab.wednesday.provider_access()
        grant = self.lab.wednesday.facility_access()
        if self.lab.access("facility", "coordinate") != grant:
            raise PermissionError
        return grant

    def _visits(self):
        return tuple(v for run in self._confirmed_runs() for v in run.visits)

    def runs(self):
        runs = tuple(self._confirmed_runs())
        if not runs:
            self.readiness.reconcile()
        return runs

    def _confirmed_runs(self):
        # Read the same confirmed appointments used by the calendar. A callout
        # removes the original trip until the replacement is approved.
        cover = self.rounds.cover
        schedule = self.rounds.schedule(only=self.rounds.start)
        if not schedule:
            return
        row, = schedule
        if row.segment:
            current = cover.current_visits(cover.assigned_visits(cover.originals()))
            if current and not cover.absent:
                yield Run(row.segment, row.travel.outbound, current)
            return
        offer = cover.book.current
        if not offer or offer.status != "accepted":
            return
        slots = offer.segment if isinstance(offer.segment, tuple) else (offer.segment,)
        outbound = {provider: minutes for provider, _, minutes, _ in OPTIONS}
        visits = cover.replacements()
        for slot in dict.fromkeys(slots):
            assigned = tuple(v for v in visits if v.provider == slot.provider)
            if assigned:
                yield Run(slot, outbound[slot.provider], assigned)

    def progress(self, visit):
        status = self.onsite.progress(visit) if self.onsite else "waiting"
        return self.rebooking.outcome(visit) if status == "queued" else status

    def authorized(self, actor, practice, site, segment):
        # The dispatch log calls this under its lock. Only read the booking plan.
        if not self._review or (practice, site) != (self.rounds.practice, SITE):
            return False
        grant, selection, runs = self._review
        return (actor == grant.id and any(r.segment == segment for r in runs)
                and self.runs() == runs and self.lab.selection == selection
                and self._access(True) == grant)

    def covered(self, grant, visits):
        monday = tuple(v for v in visits if v.start.date() == self.rounds.start)
        if grant.kind == "facility" and "coordinate" not in grant.operations:
            return False
        return bool(monday) and (grant.expires_at is None or all(v.end <= grant.expires_at for v in monday))

    def outcomes(self):
        if not self.onsite:
            return {}
        if not self.can_open(self.lab.wednesday.facility_access()):
            # Unknown progress cannot identify the next appointment reliably.
            return None
        return self.readiness.outcomes(self.lab.session, self.lab.selection)

    def can_open(self, grant):
        return self.covered(grant, (v for run in self.runs() for v in run.visits))

    def open(self):
        if self.lab.page not in ("standing", "calendar"):
            raise PermissionError
        staff = self.lab.page == "standing"
        grant = self._access(staff)
        if not self.can_open(grant) or self._access(staff) != grant:
            raise PermissionError
        self.rebooking.cancel()
        self.lab.page = STAFF_DAY if staff else SITE_DAY

    def board(self, staff):
        grant = self._access(staff)
        selection = self.lab.selection
        runs = self.runs()
        if not self.covered(grant, (v for r in runs for v in r.visits)):
            raise PermissionError
        self._actions = {}
        self._review = None
        tokens = {}
        if staff:
            ready = self.readiness.statuses(v for run in runs for v in run.visits)
            statuses = {visit: self.progress(visit) for visit in ready}
            # Only the assigned clinician's worklist shows documentation state.
            statuses = {v: "seen" if status == "wrapped" else status for v, status in statuses.items()}
        else:
            entries = self.readiness.entries(self.lab.session, selection)
            ready = {e.visit: e.ready for e in entries}
            tokens = {e.visit: e.token for e in entries}
            statuses = {e.visit: e.progress for e in entries}
            if set(tokens) != {v for r in runs for v in r.visits}:
                raise PermissionError
        rows = tuple((r, self.dispatch.get(r.segment)) for r in runs)
        if self.runs() != runs or self.lab.selection != selection or self._access(staff) != grant:
            raise PermissionError
        if staff:
            self._review = grant, selection, runs
        return rows, ready, tokens, statuses

    def reviewed_run(self):
        run, = self._review[2]
        return run

    def worklist(self, run, ready):
        if not self.onsite or not self.onsite.covers(run) or self._access(True) != self.clinician:
            return None
        return self.onsite.review(ready)

    def report_action(self, event, run, minute):
        token = "report-" + uuid4().hex
        self._actions[token] = event, run.segment, minute
        return token

    def _record_trip(self, grant, action):
        event, segment, reported = self._actions.pop(action)
        record = self.dispatch.depart if event == "depart" else self.dispatch.arrive
        trip = record(grant.id, segment, reported)
        if trip.arrived is not None and segment.provider == self.rounds.provider:
            self.onsite = OnSite(self, self.reviewed_run(), trip)
        # The walkthrough serializes actions per form. Booking checks can
        # read this flag without taking the dispatch lock inside the book.
        self.started = True
        self._actions.clear()

    def act(self, action, fields):
        staff = self.lab.page == STAFF_DAY
        grant = self._access(staff)
        if action == "back":
            self.rebooking.cancel()
            self.lab.page = "standing" if staff else "calendar"
        elif not staff:
            self._facility_action(action, grant)
        elif self.onsite and action.startswith("onsite-"):
            if grant != self.clinician or not self._review:
                raise PermissionError
            self.onsite.act(action, fields)
        elif action in self._actions:
            self._record_trip(grant, action)
        else:
            raise PermissionError

    def _facility_action(self, action, grant):
        if not self.can_open(grant):
            raise PermissionError
        if action.startswith("rebook-"):
            self.rebooking.act(action, grant)
        elif action.startswith(("ready-", "unavailable-")):
            verb, _, token = action.partition("-")
            self.readiness.set_ready(self.lab.session, self.lab.selection, token, verb == "ready")
        else:
            raise PermissionError
