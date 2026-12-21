"""Cross-role operational status for the first booked Monday."""
import re
from datetime import timedelta
from unittest import TestCase
from unittest.mock import patch

from cover_example import CHOI, TEAM, WINDOWS
from day_example import OPEN_DAY
from lab import Lab, NEXT_DAY, NOW, PRACTICE
from views import document

WILLOW = "site-A"
PROGRESS = "Monday progress"
READY_A1 = "Mark A1 ready at 09:30"
AWAY_A4 = "Mark A4 unavailable at 09:45"
LEE_LATE = "Dr. Lee left 15 min late"
KIM_LATE = "Dr. Kim left 15 min late"
READY = "Resident A1 · 09:30</span><b>Ready"
AWAY = "Resident A4 · 09:45</span><b>Unavailable"
REVIEW = "5 min · Review needed"
LATE_WINDOW = "9:25 AM – 9:35 AM"
CONTROLS = 'value="([^"]+)"[^>]*>'


class BookedMonday:
    def setUp(self):
        self.book_pair()

    def book_pair(self, skip_monday_for_first=False):
        self.lab = Lab()
        self.day = self.lab.round_day
        for action in ("login", "signin", "planner", "standing", "publish-series"):
            self.act(action)
        for resident in ("A1", "A4"):
            self.switch(WILLOW)
            self.act("series")
            skip = [NEXT_DAY.isoformat()] if skip_monday_for_first and resident == "A1" else []
            self.lab.act("review-series", {"subject": [resident], "cadence": [self.lab.cadence], "skip": skip})
            self.act("book-series")
        self.book = self.lab.standing.book
        self.booked = self.book.bookings
        self.capacity = self.book.remaining

    def act(self, action):
        self.lab.act(action, {})

    def switch(self, target):
        self.act("accounts")
        self.act(target)

    def page(self):
        return document(self.lab, "test")

    def control(self, label):
        found = re.search(CONTROLS + re.escape(label) + "</button>", self.page())
        self.assertIsNotNone(found, label)
        return found[1]

    def staff(self):
        self.switch("planner")
        self.act("standing")

    def calendar(self):
        self.switch(WILLOW)
        self.act("calendar")

    def split(self):
        self.staff()
        self.act("callout")
        self.act(WINDOWS)
        self.act(TEAM)
        self.calendar()
        self.assertNotIn(PROGRESS, self.page())
        with self.assertRaises(PermissionError):
            self.act(OPEN_DAY)
        self.act(self.control("Accept replacement"))

    def assert_unchanged(self):
        self.assertEqual(self.book.bookings, self.booked)
        self.assertEqual(self.book.remaining, self.capacity)


class RoundDayTests(BookedMonday, TestCase):
    def test_readiness_is_shared_and_delay_preserves_calendar(self):
        self.act(OPEN_DAY)
        self.act(self.control(READY_A1))
        self.act(self.control(AWAY_A4))
        self.staff()
        self.act(OPEN_DAY)
        page = self.page()
        self.assertIn(READY, page)
        self.assertIn(AWAY, page)
        self.assertNotIn("Mark A1", page)
        self.act(self.control(LEE_LATE))
        self.assertIn("9:45 AM", self.page())
        self.assertIn("10:00 AM", self.page())
        self.calendar()
        self.act(OPEN_DAY)
        site = self.page()
        self.assertIn("9:35 AM – 9:45 AM", site)
        self.assertIn("En route", site)
        self.act(self.control("Mark A4 ready at 09:45"))
        self.act("back")
        self.assertIn("Mon Jan 11, 09:30 – 09:45 · Dr. Lee", self.page())
        self.assert_unchanged()

    def test_delay_for_one_substitute_preserves_other_trip_and_route_privacy(self):
        self.split()
        self.staff()
        self.act(OPEN_DAY)
        self.act(self.control(KIM_LATE))
        self.assertIn(REVIEW, self.page())
        self.assertIn("Dr. Choi left on time", self.page())
        self.calendar()
        self.act(OPEN_DAY)
        site = self.page()
        self.assertIn(LATE_WINDOW, site)
        self.assertIn("9:35 AM – 9:45 AM", site)
        self.assertIn("Expected start</span><b>9:35 AM", site)
        for private in ("departure", "buffer", "capacity", "driving", "north", "Patel", "billing", "report-"):
            self.assertNotIn(private, site)
        self.staff()
        self.act(OPEN_DAY)
        self.act(self.control("Dr. Kim arrived at 9:30 AM"))
        delayed = "Expected start</span><b>9:35 AM"
        self.assertIn(delayed, self.page())
        self.calendar()
        self.act(OPEN_DAY)
        self.assertIn(delayed, self.page())
        self.assertIn("On site</span><b>9:30 AM", self.page())
        self.assertNotIn(LATE_WINDOW, self.page())
        self.assert_unchanged()

    def test_scheduling_only_cannot_open_or_update_readiness(self):
        self.act(OPEN_DAY)
        token = self.control(READY_A1)
        grant = self.lab.access("facility")
        self.lab.store.revoke(grant.id)
        self.lab.store.add_login(self.lab.actor, PRACTICE, "facility", grant.subject, site=grant.site,
                                 evidence="new", operations={"roster", "schedule"})
        self.calendar()
        self.assertNotIn(PROGRESS, self.page())
        for action in (OPEN_DAY, token):
            with self.assertRaises(PermissionError):
                self.act(action)
        self.assert_unchanged()

    def test_report_and_readiness_actions_do_not_cross_roles_or_selections(self):
        self.act(OPEN_DAY)
        mark = self.control(READY_A1)
        self.staff()
        self.act(OPEN_DAY)
        report = self.control(LEE_LATE)
        with self.assertRaises(PermissionError):
            self.act(mark)
        self.calendar()
        self.act(OPEN_DAY)
        for action in (report, mark):
            with self.assertRaises(PermissionError):
                self.act(action)
        self.staff()
        self.act(OPEN_DAY)
        with self.assertRaises(PermissionError):
            self.act(report)
        self.assertNotIn(READY, self.page())

    def test_late_callout_during_roster_read_prevents_departure(self):
        self.staff()
        self.act(OPEN_DAY)
        report = self.control(LEE_LATE)
        run, = self.day.runs()
        cover = self.lab.standing.cover
        current = cover.current_visits
        calls = 0

        def callout(visits):
            nonlocal calls
            calls += 1
            if calls == 2:
                self.lab.standing.leave.add((self.lab.standing.provider, NEXT_DAY))
            return current(visits)

        with patch.object(cover, "current_visits", callout):
            with self.assertRaises(PermissionError):
                self.act(report)
        self.assertEqual(calls, 2)
        self.assertIsNone(self.day.dispatch.get(run.segment))
        self.assert_unchanged()

    def test_departure_closes_monday_to_new_bookings_and_pre_trip_substitution(self):
        self.staff()
        self.act(OPEN_DAY)
        for report in (LEE_LATE, "Dr. Lee arrived at 9:40 AM"):
            self.act(self.control(report))
            self.act("back")
            page = self.page()
            self.assertIn("Monday rounds are underway", page)
            self.assertNotIn("Simulate Dr. Lee calling out", page)
            with self.assertRaises(PermissionError):
                self.act("callout")
            self.act(OPEN_DAY)
        self.switch(WILLOW)
        self.act("series")
        self.lab.act("preview", {"subject": ["A2"], "cadence": [self.lab.cadence]})
        monday, wednesday = self.lab.occurrences()[:2]
        self.assertEqual(monday.status, "pending")
        self.assertEqual(wednesday.status, "available")
        self.assert_unchanged()

    def test_transfer_during_final_check_prevents_departure(self):
        self.staff()
        self.act(OPEN_DAY)
        report = self.control(LEE_LATE)
        run, = self.day.runs()
        current = self.day.runs
        calls = 0

        def transfer():
            nonlocal calls
            calls += 1
            if calls == 2:
                self.lab.roster.transfer("move", self.lab.original_period("A", "A4"), "operator-B", "B", at=NOW)
            return current()

        with patch.object(self.day, "runs", transfer):
            with self.assertRaises(PermissionError):
                self.act(report)
        self.assertEqual(calls, 2)
        self.assertIsNone(self.day.dispatch.get(run.segment))
        self.calendar()
        self.act(OPEN_DAY)
        self.assertNotIn("Resident A4", self.page())
        self.assert_unchanged()

    def replace_grant(self, staff, end):
        kind = "staff" if staff else "facility"
        grant = next(g for g in self.lab.session.my_accounts()
                     if g.kind == kind and (staff or g.site == "A"))
        self.lab.store.revoke(grant.id)
        self.lab.store.add_login(self.lab.actor, PRACTICE, kind, grant.subject, site=grant.site,
                                 evidence=f"hours-{kind}-{end}", operations=grant.operations,
                                 expires_at=NOW + timedelta(days=7, minutes=end))
        if staff:
            self.staff()
        else:
            self.calendar()

    def test_access_must_include_the_final_visit_on_both_boards(self):
        for staff in (True, False):
            self.replace_grant(staff, 105)
            self.assertNotIn(PROGRESS, self.page())
            with self.assertRaises(PermissionError):
                self.act(OPEN_DAY)
            self.replace_grant(staff, 120)
            self.assertIn(PROGRESS, self.page())
            self.act(OPEN_DAY)
            self.assertIn("Round progress", self.page())

    def test_observed_hold_requires_a_new_answer_even_for_the_same_trip(self):
        self.act(OPEN_DAY)
        self.act(self.control(READY_A1))
        edit = self.control("Mark A1 unavailable at 09:30")
        leave = (self.lab.standing.provider, NEXT_DAY)
        self.lab.standing.leave.add(leave)
        with self.assertRaises(PermissionError):
            self.page()
        self.lab.standing.leave.remove(leave)
        self.assertNotIn(READY, self.page())
        with self.assertRaises(PermissionError):
            self.act(edit)

    def test_hold_observed_only_on_calendar_retires_readiness(self):
        self.act(OPEN_DAY)
        self.act(self.control(READY_A1))
        self.act("back")
        leave = (self.lab.standing.provider, NEXT_DAY)
        self.lab.standing.leave.add(leave)
        self.assertNotIn(PROGRESS, self.page())
        self.lab.standing.leave.remove(leave)
        self.act(OPEN_DAY)
        self.assertNotIn(READY, self.page())

    def test_hold_observed_only_on_roster_retires_readiness(self):
        self.act(OPEN_DAY)
        self.act(self.control(READY_A1))
        self.switch(WILLOW)
        leave = (self.lab.standing.provider, NEXT_DAY)
        self.lab.standing.leave.add(leave)
        self.assertIn("Next in series · Wed Jan 13", self.page())
        self.lab.standing.leave.remove(leave)
        self.act("calendar")
        self.act(OPEN_DAY)
        self.assertNotIn(READY, self.page())
        self.assertIn(READY_A1, self.page())

    def test_staff_observing_a_held_pair_also_retires_readiness(self):
        self.split()
        self.act(OPEN_DAY)
        self.act(self.control(READY_A1))
        self.staff()
        self.act(OPEN_DAY)
        leave = (CHOI, NEXT_DAY)
        self.lab.standing.leave.add(leave)
        with self.assertRaises(PermissionError):
            self.page()
        self.lab.standing.leave.remove(leave)
        self.assertNotIn(READY, self.page())

    def test_replacement_needs_new_readiness_and_conflict_hides_both_trips(self):
        self.act(OPEN_DAY)
        self.act(self.control(READY_A1))
        self.split()
        self.act(OPEN_DAY)
        self.assertNotIn(READY, self.page())
        self.staff()
        self.act(OPEN_DAY)
        report = self.control(KIM_LATE)
        self.lab.standing.leave.add((CHOI, NEXT_DAY))
        with self.assertRaises(PermissionError):
            self.act(report)
        self.calendar()
        self.assertNotIn(PROGRESS, self.page())
        self.assert_unchanged()
