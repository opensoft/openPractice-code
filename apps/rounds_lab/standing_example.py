"""Publish and book a synthetic series, separate from this week's one-off requests."""
from dataclasses import replace
from datetime import datetime, time, timedelta, timezone

from open_practice.patient_portal.facility_calendar import CalendarVisit
from open_practice.patient_portal.series_review import SeriesReview
from open_practice.recurring_rounds import preview_recurring
from open_practice.relief_coverage import Candidate
from open_practice.rounds_eligibility import Credential
from open_practice.rounds_simulator import Block
from open_practice.rounds_travel import Drive
from open_practice.standing_book import StandingBook
from open_practice.standing_capacity import Window, plan
from cover_example import DayCover
from published_example import OPERATOR, SITE
from rebook_example import SPACING

DAYS = {0: ("fixed", 180), 2: ("flexible", 120), 4: ("on-demand", 90)}


def _at(day, minute):
    return datetime.combine(day, time.min, timezone.utc) + timedelta(minutes=minute)


class StandingRounds:
    def __init__(self, lab, practice, provider, start, patterns):
        self.lab, self.practice, self.provider = lab, practice, provider
        self.start = start
        self.patterns = {k: replace(v, start=start) for k, v in patterns.items()}
        self.leave = {(provider, start + timedelta(days=9))}
        self.book = None
        self.cover = DayCover(self)
        self.review = SeriesReview(lab.store, lab.roster, clock=lambda: lab.now)
        self.saved = None

    def reserved(self, only=None):
        """Protect full planned trips, including travel, even before a site books."""
        return tuple(self._blocks(only))

    def _blocks(self, only):
        dates = {day for pattern in self.patterns.values() for day in pattern.dates()
                 if only is None or day == only}
        for day in sorted(dates):
            mode, minutes = DAYS[day.weekday()]
            block = Block(self.provider, minutes, "office", "office", frozenset({SITE}), buffer=10)
            confirmed = day != self.start + timedelta(days=4)
            yield Window(day, mode, Candidate(block, 540, confirmed))

    def schedule(self, only=None):
        windows = self.reserved(only)
        drives = []
        for window in windows:
            day = window.day
            drives.extend((Drive("office", SITE, day, 540, 720, 25),
                           Drive(SITE, "office", day, 540, 720, 20)))
        credentials = (Credential(self.practice, SITE, "rounds", self.provider, self.start),)
        return plan(self.practice, SITE, "rounds", windows, credentials, drives, leave=self.cover.unavailable)

    def publishable(self, schedule, grant):
        upcoming = tuple(r.segment for r in schedule if r.segment and self._future(r.day))
        if grant.expires_at and any(_at(s.day, s.start + s.minutes) > grant.expires_at for s in upcoming):
            return ()
        return upcoming

    def _future(self, day):
        return self.lab.now <= _at(day, 540) and not (day == self.start and self.lab.round_day.started)

    def staff_action(self, action):
        grant = self.lab.wednesday.provider_access()
        if action == "standing":
            self.lab.page = "standing"
        elif action == "back":
            self.lab.page = "planner"
        elif action == "callout" or action.startswith("substitute-"):
            self.cover.staff_action(action)
        elif action == "publish-series" and self.book is None:
            segments = self.publishable(self.schedule(), grant)
            if not segments or self.lab.wednesday.provider_access() != grant:
                raise PermissionError
            self.book = StandingBook(segments, authorize=self._authorized, covered=self._covered,
                                     returned=self.lab.round_day.rebooking.authorized)
        else:
            raise PermissionError

    def active(self, grant):
        return self.book is not None and (grant.subject, grant.site) == (OPERATOR, SITE)

    def _need(self, resident):
        return self.lab.operations.duration.apply((self.lab.need(resident),))[0]

    def _visit(self, need, admission, provider, start):
        return CalendarVisit(self.practice, OPERATOR, SITE, need.patient, admission, provider,
                             _at(need.day, start), _at(need.day, start + need.minutes))

    def visits(self, reference=None):
        if self.book:
            for row in self.book.bookings:
                if reference is None or row.need.reference == reference:
                    yield self._visit(row.need, row.service_start, row.provider, row.start)

    def visit_references(self):
        # A replacement keeps the admission and start time. Match privately
        # so the facility calendar never needs to expose a visit reason.
        if not self.book:
            return {}
        return {(r.need.patient, r.service_start, _at(r.need.day, r.start)): r.need.reference
                for r in self.book.bookings}

    def confirmed_visits(self, schedule=None):
        """Keep unavailable dates reserved internally, outside the confirmed calendar."""
        if self.book:
            rows = self.schedule() if schedule is None else schedule
            covered = {row.day for row in rows if row.segment}
            yield from (visit for visit in self.visits() if visit.start.date() in covered)
            yield from self.cover.replacements()

    def _authorized(self, actor, need, admission, segment):
        # Called under the book lock. Do not re-enter the calendar or the book.
        grant = self.lab.wednesday.facility_access()
        if actor != self.lab.actor or self._need(need.patient).minutes != need.minutes:
            return False
        if self._near_follow_up(need.day, self.lab.schedule.demand(actor, SITE), need.patient):
            return False
        visit = self._visit(need, admission, segment.provider, segment.start)
        period = self.lab.roster.require_resident(self.lab.session, self.lab.selection, need.patient)
        return (visit.within(period) and visit.start >= self.lab.now
                and (grant.expires_at is None or visit.end <= grant.expires_at)
                and self.lab.wednesday.facility_access() == grant)

    def _covered(self, segments):
        selection = self.lab.selection
        grant = self.lab.wednesday.facility_access()
        windows = self._windows()
        return (selection == self.lab.selection and self.lab.wednesday.facility_access() == grant
                and all(self._current(s, windows) for s in segments))

    def _windows(self):
        return {r.day: r.segment for r in self.schedule() if r.segment and self._future(r.day)}

    @staticmethod
    def _current(segment, windows):
        window = windows.get(segment.day)
        return (window is not None and (window.mode, window.provider) == (segment.mode, segment.provider)
                and window.start <= segment.start
                and window.start + window.minutes == segment.start + segment.minutes)

    @staticmethod
    def _near_follow_up(day, requested, resident):
        return any(n.patient == resident and n.day is not None and n.reference.startswith("follow-up-")
                   and abs((n.day - day).days) < SPACING for n in requested)

    def _existing(self, resident):
        # An outstanding request may also be on the calendar. Retain the
        # committed time and flag changes on that date independently.
        prior = {}
        conflicts = set()
        requested = self.lab.requests(SITE)
        for need in self.lab.wednesday.existing() + requested:
            if need.patient != resident or need.reference != "checkup" or need.day is None:
                continue
            first = prior.setdefault(need.day, need)
            if need.minutes not in (None, first.minutes) or need.provider not in (None, first.provider):
                conflicts.add(need.day)
        return tuple(prior.values()), conflicts, requested

    def occurrences(self):
        grant = self.lab.wednesday.facility_access()
        if not self.book:
            raise PermissionError
        resident = self.lab.resident
        period = self.lab.roster.require_resident(self.lab.session, self.lab.selection, resident)
        existing, conflicts, requested = self._existing(resident)
        windows = self._windows()
        remaining = {s.day: s for s in self.book.remaining if self._current(s, windows)}
        booked = {v.start.date(): v for v in self.visits("checkup")
                  if v.resident == resident and v.within(period)}

        def allowed(need, end):
            visit = booked.get(need.day)
            if visit:
                return end is None or visit.end <= end
            segment = remaining.get(need.day)
            if segment is None:
                return True
            start = _at(need.day, segment.start)
            finish = start + timedelta(minutes=need.minutes or 1)
            return start >= self.lab.now and (end is None or finish <= end)

        rows = preview_recurring(
            self._need(resident), self.patterns[self.lab.cadence], remaining.values(),
            authorize=lambda n: allowed(n, grant.expires_at),
            in_service=lambda n: allowed(n, period.end), skip=self.lab.skipped, existing=existing)
        if not self.lab.roster.is_current(period) or self.lab.wednesday.facility_access() != grant:
            raise PermissionError
        return tuple(self._review_occurrence(row, conflicts, requested, resident) for row in rows)

    def _review_occurrence(self, row, conflicts, requested, resident):
        if row.status == "available" and self._near_follow_up(row.need.day, requested, resident):
            return replace(row, status="pending", reason="Dated request needs review.", segment=None)
        if row.status == "existing" and row.need.day in conflicts:
            return replace(row, status="pending", reason="Request details need review.")
        return row

    def _proposal(self):
        period = self.lab.roster.require_resident(self.lab.session, self.lab.selection, self.lab.resident)
        rows = tuple(row for row in self.occurrences() if row.status == "available")
        if not rows or not self.lab.roster.is_current(period):
            raise PermissionError
        visits = tuple(self._visit(row.need, period.start, row.segment.provider, row.segment.start)
                       for row in rows)
        return rows, visits

    def prepare(self):
        _, visits = self._proposal()
        self.saved = self.review.prepare(self.lab.session, self.lab.selection, visits)
        self.lab.page = "confirm-series"

    def reviewed(self):
        if not self.saved:
            raise PermissionError
        rows, visits = self._proposal()
        current = self.review.resolve(self.lab.session, self.lab.selection, self.saved, visits)
        return rows, current

    def decide(self, action):
        self.lab.wednesday.facility_access()
        if action == "back":
            self.lab.page = "series"
        elif action == "book-series":
            rows, visits = self.reviewed()
            confirmed = self.book.confirm(self.lab.actor, rows, visits[0].service_start, self.saved)
            self.lab.wednesday.enter_calendar()
            self.lab.wednesday.notice = f"Recurring visits booked · {len(confirmed)}"
        else:
            raise PermissionError
        self.saved = None
