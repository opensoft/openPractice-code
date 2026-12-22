"""Facility demand, reviewed historical rounds and a two-block weekly review."""

from dataclasses import asdict
from datetime import timedelta
import json

from open_practice.group_scheduling import Segment
from open_practice.patient_portal.facility_requests import DurationChanged
from open_practice.rebalance import RebalanceReview, WeekInputs
from open_practice.reviewed_timings import ReviewedTimings
from open_practice.round_dispatch import RoundDispatch
from open_practice.round_events import ReturnTrip, RoundEvents, WeeklyRebalance
from open_practice.round_queue import QueueVisit, Slot
from open_practice.rounds_session import RoundsSession, Visit as RoundVisit
from open_practice.rounds_simulator import Block, Visit

from weekly_requests import TWICE_WEEKLY, weekly_pattern
from practice import NOW, PRACTICE, ROSTERS, SITES, require, select_role, selected

STAFF = "planner"
PROVIDER = "Dr. Choi"
WEEK = NOW.date()
TRIPS = ((12, 8, 22), (13, 9, 23), (11, 7, 21))
RETURN_MINUTES = (18, 19, 17)


def request(practice, session, site, refs):
    selection = select_role(session, "facility", site)
    session.require(selection, "coordinate")
    residents = selected(refs, practice.roster.residents(session, selection))
    practice.requests.submit(session, selection, residents)


def demand(practice, sites=tuple(SITES)):
    """Combine the original fixed demo admissions with subsequently submitted needs."""
    active = set()
    with practice.connection() as db:
        for site in sites:
            org = "group-" + site
            periods = practice.roster.active_periods(PRACTICE, org, site, ROSTERS[site])
            saved = db.execute("SELECT resident,admission FROM facility_requests "
                               "WHERE practice=? AND organization=? AND site=?", (PRACTICE, org, site))
            requested = {tuple(row) for row in saved}
            for ref, period in periods.items():
                if period is None:
                    continue
                if (ref, period.start.isoformat()) in requested or practice.requests.seeded(db, period):
                    active.add(ref)
    return active


def inputs(practice, store, week):
    active = demand(practice)
    visits = tuple(Visit(r, site, 15) for site, refs in ROSTERS.items() for r in refs if r in active)
    points = (*SITES, "office")
    travel = {(a, b): 15 if "office" in (a, b) else 5 if a[0] == b[0] else 30
              for a in points for b in points if a != b}
    blocks = [Block(PROVIDER, m, "office", "office", frozenset(SITES), buffer=15) for m in (180, 120)]
    calendar = WeekInputs(*blocks, visits, travel, dict.fromkeys(SITES, 5),
                          (("N1", "S1"), ("S2", "N2")), revision=len(active), protected=("N1",))
    contacts = {v.id: ("contact", v.id, "follow-up") for v in visits}
    return store.week(STAFF, PRACTICE, week, calendar, contacts=contacts, period="morning")


def date_of(site, index):
    return WEEK - timedelta(days=21 - index * 7 - list(SITES).index(site))


def signature(snapshot):
    return snapshot.revision, snapshot.timing_revision


class Planner:
    """One trusted selection per action. Only the SQL records survive logout."""

    def __init__(self, practice, session):
        self.practice = practice
        self.session = session
        self.selection = select_role(session, "staff")
        self.check("schedule")
        self.store = ReviewedTimings(practice.path, PRACTICE, authorize=self.authorize)

    def check(self, operation):
        if self.session._store is not self.practice.accounts:
            raise PermissionError("Select a staff account in this practice.")
        grant = self.session.require(self.selection, operation)
        return grant.kind == "staff" and grant.subject == STAFF and grant.practice == PRACTICE

    def authorize(self, actor, practice, operation="forecast"):
        right = {"forecast": "schedule", "approve": "review", "record": "conduct_rounds"}[operation]
        return (actor, practice) == (STAFF, PRACTICE) and self.check(right)

    def snapshot(self, practice=PRACTICE, week=WEEK):
        require((practice, week) == (PRACTICE, WEEK))
        return inputs(self.practice, self.store, week)

    def weekly_requests(self):
        return self.practice.requests.for_review(self, PRACTICE, ROSTERS, SITES)

    def recorded(self, site, *, returns=False):
        require(site in SITES and self.check("review"))
        key = ["travel", site, "office", "morning"] if returns else ["setup", site]
        with self.practice.connection() as db:
            return sum(json.loads(r[0])["key"] == key for r in db.execute(
                "SELECT body FROM round_observations WHERE practice=?", (PRACTICE,)))

    def closeout(self, site, index, *, include_return=False):
        require(0 <= index < len(TRIPS) and index == self.recorded(site))
        drive, setup, minutes = TRIPS[index]
        segment = Segment(date_of(site, index), PROVIDER, 60, confirmed=True, start=540)
        stream = RoundEvents(PRACTICE, site, segment, "UTC", "office", "morning")
        residents = ROSTERS[site]

        def dispatch_access(actor, practice, location, window):
            return site == location and window == segment and self.authorize(actor, practice, "record")

        def visit_access(actor, practice, location, role, ref):
            return site == location and ref in residents and self.authorize(actor, practice, "record")

        trip = RoundDispatch(PRACTICE, site, authorize=dispatch_access)
        trip.depart(STAFF, segment, 540 - drive - setup)
        trip.arrive(STAFF, segment, 540 - setup)
        visits = tuple(RoundVisit("visit-" + r, r) for r in residents)
        work = RoundsSession(PRACTICE, site, visits, segment=segment, authorize=visit_access)
        bookings, contacts, types = [], [], {}
        for i, visit in enumerate(visits):
            ref = visit.reference
            work.start(STAFF, ref)
            work.end(STAFF, ref)
            bookings.append(QueueVisit(ref, 540+i*15, 555+i*15, "seen", True))
            contacts.append(Slot(ref, 540+i*minutes, 540+(i+1)*minutes))
            types[ref] = "follow-up"
        work.close(STAFF, owner="team", missed={})
        return_trip = None
        if include_return is True:  # Only clients displaying the return leg can confirm it.
            depart = contacts[-1].end + 5
            return_trip = ReturnTrip("office", "morning", depart, depart + RETURN_MINUTES[index])
        return stream.record(self.store, STAFF, trip, work, bookings=tuple(bookings),
                             return_trip=return_trip,
                             contacts=tuple(contacts), visit_types=types, setup=(540-setup, 540))

    def history(self):
        require(self.check("schedule"))
        with self.practice.connection() as db:
            return db.execute("SELECT * FROM comparisons ORDER BY rowid DESC").fetchall()

    def compare(self, expected, decision=None):
        require(self.check("review") and signature(self.snapshot()) == expected)
        board = RebalanceReview(PRACTICE, authorize=self.authorize, read=self.snapshot)
        proposal = WeeklyRebalance(board, enabled=True).tick(STAFF, NOW)
        result = json.dumps(asdict(proposal.result), sort_keys=True)
        if decision is not None:
            proposal = board.review(STAFF, proposal.id, decision)
        with self.practice.connection() as db:
            if decision is None:
                db.execute("INSERT OR IGNORE INTO comparisons VALUES (?,?,?,?,?)",
                           (*expected, proposal.trigger, result, proposal.status))
            else:
                changed = db.execute("UPDATE comparisons SET status=? WHERE calendar=? AND timings=? "
                                     "AND result=? AND status='pending'",
                                     (proposal.status, *expected, result))
                require(changed.rowcount == 1)


def roster_view(practice, session, site, *, selection=None):
    """Expose only forecasts for the resident list the membership can see."""
    selection = selection or select_role(session, "facility", site)
    grant = session.require(selection, "coordinate")
    require((grant.practice, grant.subject, grant.site) == (PRACTICE, "group-" + site, site))
    residents = practice.roster.residents(session, selection)
    visits = practice.forecast(site, residents)
    active = demand(practice, (site,))
    for resident in residents:
        practice.roster.require_resident(session, selection, resident)
    return [(v.id, v.minutes, v.id in active) for v in visits]


class RosterForm:
    """Hold the site, current grant selection and draft revision behind one-use buttons."""

    def __init__(self, practice, session, site):
        self.session = session
        self.selection = select_role(session, "facility", site)
        self.queue = practice.requests
        self.rows = roster_view(practice, session, site, selection=self.selection)
        self.draft = self.queue.draft(session, self.selection)
        self.weekly, requested = self.queue.weekly_state(session, self.selection)
        self.available = tuple(ref for ref, _, waiting in self.rows if not waiting and ref not in requested)
        self.minutes = sum(m for ref, m, waiting in self.rows if not waiting and ref in self.draft.residents)
        self.review = self.draft.needs_review or not set(self.draft.residents) <= set(self.available)

    def instructions(self):
        if self.review:
            return "The roster changed. Review the current residents and save again before submitting."
        if self.draft.residents:
            return f"Shared draft · {self.minutes} patient minutes. Save any changes before submitting."
        return "Save for the next shift or request visits now. Only submitted requests count toward rounds."

    def choices(self, ui):
        actions = [("Save draft", lambda refs: self.apply(ui, refs, save=True))]
        if not self.review:
            label = "Submit saved draft" if self.draft.residents else "Add to rounds"
            actions.append((label, lambda refs: self.apply(ui, refs, save=False)))
            if self.draft.residents:
                actions.extend(self.dated_choices(ui))
        return actions

    def checked(self, ui):
        if ui.roster_edits and not self.review:
            site, revision, refs = ui.roster_edits
            if (site, revision) == (ui.site, self.draft.revision) and set(refs) <= set(self.available):
                return refs
        return self.draft.residents

    def _date_view(self, ui, refs, later):
        require(self.queue.draft(self.session, self.selection) == self.draft)
        ui.roster_edits = None
        if set(refs) != set(self.draft.residents):
            ui.roster_edits = (ui.site, self.draft.revision, selected(refs, self.available) if refs else ())
            ui.message = "Save the changed selection before choosing dates."
            return
        ui.later_draft = self.draft.revision if later else None

    def _single(self, ui, day):
        return (f"Request only {day:%a %b %d}",
                lambda refs: self.apply(ui, refs, save=False, weekday=day.weekday(), single_date=day))

    def dated_choices(self, ui):
        minutes = {ref: length for ref, length, _ in self.rows}
        allowed = self.queue.request_dates(self.session, self.selection, self.draft, minutes)
        later = sorted(day for day in allowed if day >= WEEK + timedelta(days=7))
        if later and ui.later_draft == self.draft.revision:
            yield "First week and repeat options", lambda refs: self._date_view(ui, refs, False)
            for day in later:
                yield self._single(ui, day)
            return
        if later:
            yield "Choose a later date", lambda refs: self._date_view(ui, refs, True)
        for day, caption in ((0, "Request 3 Mondays"), (2, "Request 3 Wednesdays"),
                             (4, "Request 3 on-demand Fridays")):
            dates = weekly_pattern(WEEK, day).dates()
            if dates[0] in allowed:
                yield self._single(ui, dates[0])
            if allowed.issuperset(dates):
                yield caption, lambda refs, d=day: self.apply(ui, refs, save=False, weekday=d)
            for interval in (2, 4):
                spaced = weekly_pattern(WEEK, day, every_weeks=interval).dates()
                if allowed.issuperset(spaced):
                    label = f"Every {interval} weeks · " + ", ".join(f"{d:%a %b %d}" for d in spaced)
                    yield label, lambda refs, d=day, n=interval: self.apply(
                        ui, refs, save=False, weekday=d, every_weeks=n)
        if allowed.issuperset(weekly_pattern(WEEK, TWICE_WEEKLY).dates()):
            yield ("Request Mondays and Wednesdays for 3 weeks",
                   lambda refs: self.apply(ui, refs, save=False, weekday=TWICE_WEEKLY))

    def apply(self, ui, refs, *, save, weekday=None, single_date=None, every_weeks=1):
        require(type(every_weeks) is int)
        require((single_date is None and every_weeks == 1) or (weekday is not None and not save))
        args = self.session, self.selection
        self.session.require(self.selection, "coordinate")
        if self.queue.draft(*args).revision != self.draft.revision:
            ui.message = "Another shift or the roster changed this draft. Review the latest selection."
            return
        people = selected(refs, self.available) if refs else ()
        ui.roster_edits = None
        if save:
            self.queue.save_draft(*args, people, revision=self.draft.revision)
            ui.message = "Draft saved for the next shift." if people else "Draft cleared."
            return
        require(not self.review)
        if self.draft.residents and set(people) != set(self.draft.residents):
            if weekday is not None or not people:
                ui.roster_edits = (ui.site, self.draft.revision, people)
                ui.message = "Save the changed selection before submitting."
            else:
                ui.message = "Saved draft restored. Reselect residents. Save the changed selection before submitting."
            return
        require(people)
        expected = {ref: minutes for ref, minutes, _ in self.rows if ref in people}
        try:
            if weekday is not None:
                require(self.draft.residents and not save)
                self.queue.submit_weekly(*args, self.draft, weekday, expected,
                                         single_date=single_date, every_weeks=every_weeks)
                label = "Weekly requests" if single_date is None else f"Requests for {single_date:%b %d}"
                if weekday == TWICE_WEEKLY:
                    label = f"{6 * len(people)} requests over three weeks"
                elif every_weeks in (2, 4):
                    spacing = "two" if every_weeks == 2 else "four"
                    label = f"{3 * len(people)} requests at {spacing}-week intervals"
                ui.message = f"{label} sent for practice review. No time is reserved."
                return
            if self.draft.residents:
                self.queue.submit_draft(*args, revision=self.draft.revision, expected_minutes=expected)
            else:
                self.queue.submit(*args, people, empty_revision=self.draft.revision, expected_minutes=expected)
        except DurationChanged:
            ui.message = "Estimates changed. Review the current minutes before submitting."
            return
        ui.message = "The practice can now see the selected residents in its rounds demand."
