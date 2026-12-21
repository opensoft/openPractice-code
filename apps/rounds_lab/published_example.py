"""One fictional Wednesday commitment. No writes outside this walkthrough."""
from datetime import datetime, time, timedelta, timezone
from uuid import uuid4

from components import choice
from open_practice.group_scheduling import Need, Segment
from open_practice.patient_portal.facility_calendar import CalendarVisit, FacilityCalendar
from open_practice.published_rounds import RoundBook
from open_practice.rounds_simulator import Block
from open_practice.rounds_travel import Drive, capacity

SITE = "A"
OPERATOR = "operator-A"
ORIGINS = {"office": "Practice office", "home": "Provider home"}
MODES = {"fixed": "Fixed", "flexible": "Flexible"}
SOURCES = {"normal": "Dated estimates", "missing": "Return trip missing",
           "fallback": "Reviewed return allowance"}


class WednesdayRound:
    """The sample practice uses UTC as its local clock. One actor per walkthrough."""

    def __init__(self, lab, practice, provider, day):
        self.lab = lab
        self.practice = practice
        self.provider = provider
        self.day = day
        self.book = None
        self.calendar = FacilityCalendar(lab.store, lab.roster, self._calendar_visits)
        self.saved = None
        self.notice = ""
        self.origin = "office"
        self.mode = "fixed"
        self.source = "normal"
        self.home_allowed = False

    def provider_access(self):
        grant = self.lab.access("staff", "conduct_rounds")
        if self.lab.access("staff") != grant:
            raise PermissionError
        return grant

    def facility_access(self):
        grant = self.lab.access("facility", "roster")
        if (grant.subject, grant.site) != (OPERATOR, SITE) or self.lab.access("facility") != grant:
            raise PermissionError
        return grant

    def enter_provider(self):
        self.provider_access()
        self.lab.page = "publication"

    def enter_calendar(self):
        self.facility_access()
        self.notice = ""
        self.lab.page = "calendar"

    def estimate(self):
        block = Block(self.provider, 120, self.origin, "office", frozenset({SITE}), buffer=15)
        drives = [Drive("home", SITE, self.day, 540, 600, 10),
                  Drive("office", SITE, self.day, 540, 600, 25)]
        if self.source == "normal":
            drives.extend([Drive(SITE, "office", self.day, 540, 600, 20),
                           Drive(SITE, "office", self.day, 600, 660, 30)])
        elif self.source == "fallback":
            drives.append(Drive(SITE, "office", self.day, 540, 660, 35, fallback=True))
        return capacity(block, SITE, self.day, 540, 5, drives, home_allowed=self.home_allowed)

    def _configure(self, action, fields):
        authorized = self.provider_access()
        if self.book:
            raise PermissionError
        if action == "consent":
            self.home_allowed = not self.home_allowed
            if not self.home_allowed:
                self.origin = "office"
            return
        origin = choice(fields, "departure", ORIGINS)
        mode = choice(fields, "mode", MODES)
        source = choice(fields, "travel", SOURCES)
        if origin == "home" and not self.home_allowed:
            raise PermissionError
        if action == "estimate":
            self.origin, self.mode, self.source = origin, mode, source
            return
        if action != "publish" or (origin, mode, source) != (self.origin, self.mode, self.source):
            raise ValueError
        plan = self.estimate()
        if plan is None or self._at(540) < self.lab.now or self.provider_access() != authorized:
            raise PermissionError
        segment = Segment(self.day, self.provider, plan.minutes, self.mode, confirmed=True, start=plan.start)
        self.book = RoundBook(self.practice, SITE, segment, authorize=self._authorize)

    def _at(self, minute):
        return datetime.combine(self.day, time.min, timezone.utc) + timedelta(minutes=minute)

    def _authorize(self, actor, practice, site, resident):
        if (actor, practice, site) != (self.lab.actor, self.practice, SITE):
            return None
        grant = self.facility_access()
        segment = self.book.segment
        period = self.lab.roster.require_resident(self.lab.session, self.lab.selection, resident)
        finish = self._at(segment.start + segment.minutes)
        if self._at(segment.start) < self.lab.now:
            return None
        if any(end and end < finish for end in (period.end, grant.expires_at)):
            return None
        return period.start if self.facility_access() == grant else None

    def _visits(self):
        if self.book:
            for row in self.book.receipts:
                if row.status == "booked":
                    yield CalendarVisit(self.practice, OPERATOR, SITE, row.need.patient, row.service_start,
                                        self.provider, self._at(row.start), self._at(row.end))

    def _all_visits(self):
        yield from self._visits()
        yield from self.lab.relief.accepted()

    def _calendar_visits(self):
        # Roster, calendar and saved-list reads can all observe a coverage hold.
        self.lab.round_day.readiness.reconcile()
        # Standing appointments do not discharge one-off requests for this week.
        yield from self._all_visits()
        yield from self.lab.standing.confirmed_visits()

    def current(self):
        """Trusted practice projection. Never expose old admissions to the facility."""
        return tuple(v for v in self._visits() if v.within(
            self.lab.roster.active_period(self.practice, OPERATOR, SITE, v.resident)))

    def pending_counts(self):
        self.provider_access()
        requests = {n.patient for n in self.lab.requests(SITE)
                    if n.reference == "checkup" and n.day is None}
        history = self.lab.relief.history()
        resolved = {(o.need, o.service_start) for o, covered in history if covered and o.status == "accepted"}
        held = {(o.need, o.service_start) for o, covered in history if not covered and o.status != "declined"}
        pending = [r for r in self.book.receipts
                   if r.status == "requested" and (r.need, r.service_start) not in resolved]
        segment = self.book.segment
        finish = self._at(segment.start + segment.minutes)
        active = 0
        for row in pending:
            if (row.need, row.service_start) in held:
                continue
            period = self.lab.roster.active_period(self.practice, OPERATOR, SITE, row.need.patient)
            if (row.need.patient in requests and period and period.start == row.service_start
                    and (period.end is None or period.end >= finish)):
                active += 1
        return active, len(pending) - active

    def outstanding(self, needs):
        booked = {v.resident for v in self._all_visits() if v.within(
            self.lab.roster.active_period(self.practice, OPERATOR, SITE, v.resident))}
        return tuple(n for n in needs if not (n.patient in booked and n.reference == "checkup"
                                              and n.day is None))

    def existing(self):
        """Avoid offering a second appointment for a booked checkup on this date."""
        self.facility_access()
        rows = self.calendar.entries(self.lab.session, self.lab.selection)
        references = self.lab.standing.visit_references()
        return tuple(Need(v.resident, references.get((v.resident, v.service_start, v.start), "checkup"),
                          (v.end - v.start) // timedelta(minutes=1), v.start.date(), v.provider) for v in rows)

    def roster_data(self):
        """Join calendar and queue by admission after both sources finish reading."""
        grant = self.facility_access()
        roster = self.lab.roster
        periods = {p: roster.active_period(self.practice, OPERATOR, SITE, p)
                   for p in roster.residents(self.lab.session, self.lab.selection)}
        needs = self.lab.requests(SITE)
        rows = self.calendar.entries(self.lab.session, self.lab.selection)
        current = {p: period for p, period in periods.items() if period and roster.is_current(period)}
        if self.facility_access() != grant:
            raise PermissionError
        return rows, tuple((n, current[n.patient]) for n in needs if n.patient in current)

    def calendar_data(self):
        grant = self.facility_access()
        if not self.book:
            return (), {}, {}
        rows, requests = self.roster_data()
        choices, pending = self._choices((n, stay) for n, stay in requests
                                         if n.reference == "checkup" and n.day is None)
        if self.facility_access() != grant:
            raise PermissionError
        return rows, choices, pending

    def _choices(self, checkups):
        choices, pending = {}, {}
        prior = {(r.need.patient, r.service_start): r for r in self.book.receipts}
        for need, period in checkups:
            admission = period.start
            receipt = prior.get((need.patient, admission))
            if self._authorize(self.lab.actor, self.practice, SITE, need.patient) != admission:
                pending[need.patient] = "Window or service period needs review."
            elif need.provider not in (None, self.provider):
                pending[need.patient] = "Different provider required."
            elif receipt is None:
                choices[need.patient] = need, admission
            elif receipt.status == "requested":
                pending[need.patient] = (receipt.reason if receipt.need == need
                                         else "Estimate changed. Practice review required.")
        return choices, pending

    def _reserve(self, fields):
        _, choices, _ = self.calendar_data()
        people = fields.get("visit", [])
        if not people or len(people) != len(set(people)) or not set(people) <= choices.keys():
            raise ValueError
        booked = 0
        # Roster request order is authoritative. Each resident remains independent.
        for resident, (need, admission) in choices.items():
            if resident in people:
                row = self.book.reserve(self.lab.actor, need, uuid4().hex, expected_service_start=admission)
                booked += row.status == "booked"
        self.notice = f"{booked} booked · {len(people) - booked} requested"

    def _calendar_action(self, action, fields):
        self.facility_access()
        session, selection = self.lab.session, self.lab.selection
        if action.startswith("cover-"):
            self.notice = self.lab.standing.cover.respond(action)
        elif action.startswith(("accept-", "decline-")):
            self.notice = self.lab.relief.respond(action)
        elif action == "reserve":
            self._reserve(fields)
        elif action == "prepare" and self.calendar.entries(session, selection):
            self.saved = self.calendar.prepare(session, selection)
            self.notice = "Visit list prepared for this session."
        elif action == "collect" and self.saved:
            try:
                rows = self.calendar.collect(session, selection, self.saved)
                self.notice = f"Visit list verified · {len(rows)} current"
            except PermissionError:
                self.notice = "Saved list unavailable. Review the current calendar."
            self.saved = None
        else:
            raise PermissionError

    def act(self, action, fields):
        self.notice = ""
        if action == "back":
            if self.lab.page == "calendar":
                self.facility_access()
                self.lab.page = "roster"
            else:
                self.provider_access()
                self.lab.page = "planner"
        elif self.lab.page == "calendar":
            self._calendar_action(action, fields)
        else:
            self._configure(action, fields)
