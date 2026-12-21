"""Facility demand, reviewed historical rounds and a two-block weekly review."""

from dataclasses import asdict
from datetime import timedelta
import json

from open_practice.group_scheduling import Segment
from open_practice.rebalance import RebalanceReview, WeekInputs
from open_practice.reviewed_timings import ReviewedTimings
from open_practice.round_dispatch import RoundDispatch
from open_practice.round_events import ReturnTrip, RoundEvents, WeeklyRebalance
from open_practice.round_queue import QueueVisit, Slot
from open_practice.rounds_session import RoundsSession, Visit as RoundVisit
from open_practice.rounds_simulator import Block, Visit

from practice import NOW, PRACTICE, ROSTERS, SITES, require, select_role, selected

STAFF = "planner"
PROVIDER = "Dr. Choi"
WEEK = NOW.date()
TRIPS = ((12, 8, 22), (13, 9, 23), (11, 7, 21))
RETURN_MINUTES = (18, 19, 17)


def request(practice, session, site, refs):
    selection = select_role(session, "facility", site)
    session.require(selection, "coordinate")
    roster = practice.roster
    with practice.connection() as db:
        for ref in selected(refs, roster.residents(session, selection)):
            roster.require_resident(session, selection, ref)
            db.execute("INSERT OR IGNORE INTO demand VALUES (?)", (ref,))


def demand(practice):
    with practice.connection() as db:
        return {r[0] for r in db.execute("SELECT resident FROM demand")}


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
        grant = self.session.require(self.selection, operation)
        return grant.kind == "staff" and grant.subject == STAFF and grant.practice == PRACTICE

    def authorize(self, actor, practice, operation="forecast"):
        right = {"forecast": "schedule", "approve": "review", "record": "conduct_rounds"}[operation]
        return (actor, practice) == (STAFF, PRACTICE) and self.check(right)

    def snapshot(self, practice=PRACTICE, week=WEEK):
        require((practice, week) == (PRACTICE, WEEK))
        return inputs(self.practice, self.store, week)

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


def roster_view(practice, session, site):
    """Expose only forecasts for the resident list the membership can see."""
    selection = select_role(session, "facility", site)
    residents = practice.roster.residents(session, selection)
    store = ReviewedTimings(practice.path, PRACTICE, authorize=lambda a, p, op: (
        a == STAFF and p == PRACTICE and op == "forecast"))
    visits = tuple(Visit(r, site, 15) for r in residents)
    block = Block(PROVIDER, 180, "office", "office", frozenset((site,)))
    data = WeekInputs(block, block, visits, {}, {}, ((site,), ()), revision=1)
    forecast = store.week(STAFF, PRACTICE, WEEK, data, period="morning",
                          contacts={r: ("contact", r, "follow-up") for r in residents})
    active = demand(practice)
    for resident in residents:
        practice.roster.require_resident(session, selection, resident)
    return [(v.id, v.minutes, v.id in active) for v in forecast.visits]
