"""Synthetic practice and facility interactions for published recurring rounds."""
from datetime import timedelta
from unittest import TestCase

from unittest.mock import patch

from lab import ACTOR, CADENCES, Lab, NEXT_DAY, NOW, PRACTICE, ServicePeriod, groups
from views import document

WILLOW = "site-A"
REVIEW = "review-series"
CONFIRM = "book-series"
PUBLISH = "publish-series"
DATES = "4 available · 2 pending"
JAN_13 = "2027-01-13"


class StandingTests(TestCase):
    def setUp(self):
        self.lab = Lab()
        self.example = self.lab.standing
        for step in ("login", "signin", "planner", "standing"):
            self.act(step)
        self.assertIn("120 visit min", self.page())
        self.act(PUBLISH)
        self.book = self.example.book
        self.open_series()

    def act(self, step, **fields):
        self.lab.act(step, fields)

    def page(self):
        return document(self.lab, "preview")

    def switch(self, role):
        self.act("accounts")
        self.act(role)

    def open_series(self):
        self.switch(WILLOW)
        self.act("series")

    def select(self, resident="A4", *, skip=(), pattern=0, action=REVIEW):
        self.act(action, subject=[resident], cadence=[tuple(CADENCES)[pattern]], skip=list(skip))

    def test_reserve_only_the_reviewed_dates_and_keep_other_requests(self):
        before = self.lab.requests("A")
        self.assertIn(DATES, self.page())
        self.select("A1", skip=[JAN_13], action="preview")
        self.assertIn("3 available · 2 pending", self.page())
        self.select("A1", skip=[JAN_13])
        self.assertFalse(self.book.bookings)
        self.assertIn("09:30 – 09:45", self.page())
        self.assertNotIn("Jan 13", self.page())
        self.act(CONFIRM)
        self.assertEqual([v.need.day.day for v in self.book.bookings], [11, 18, 22])
        self.assertEqual(self.lab.requests("A"), before)
        page = self.page()
        self.assertIn("Recurring visits booked · 3", page)
        self.assertIn("Fri Jan 22, 09:30", page)
        for term in ("office", "driving", "on leave"):
            self.assertNotIn(term, page.lower())
        self.act("prepare")
        self.act("collect")
        self.assertIn("Visit list verified · 3 current", self.page())
        self.act("back")
        self.act("series")
        self.assertEqual([r.status for r in self.lab.occurrences()],
                         ["existing", "available", "pending", "existing", "pending", "existing"])
        self.select("A1")
        self.act(CONFIRM)
        self.assertEqual(len(self.book.bookings), 4)

    def test_share_minutes_but_never_assign_a_full_friday(self):
        for resident in ("A4", "A3", "A2"):
            self.select(resident)
            self.act(CONFIRM)
            self.open_series()
        friday = [v for v in self.book.bookings if v.need.day.weekday() == 4]
        self.assertEqual([(v.start, v.end) for v in friday], [(570, 585), (585, 600)])
        self.assertEqual(len(self.book.bookings), 11)
        self.select("A3", action="preview")
        self.assertNotIn("Review available visits", self.page())

    def test_pending_unknown_and_changed_estimates(self):
        self.select("A5", action="preview")
        self.assertIn("0 available · 6 pending", self.page())
        with self.assertRaises(PermissionError):
            self.select("A5")
        self.select("A1")
        self.lab.operations.duration.override = 30
        with self.assertRaises(PermissionError):
            self.act(CONFIRM)
        self.assertFalse(self.book.bookings)

    def test_withdrawn_coverage_does_not_partially_book_the_previously_reviewed_dates(self):
        self.select()
        self.example.leave.add((self.example.provider, NEXT_DAY))
        with self.assertRaises(PermissionError):
            self.act(CONFIRM)
        self.assertFalse(self.book.bookings)

    def test_review_does_not_survive_grant_revocation(self):
        self.select()
        self.lab.store.revoke(self.lab.access("facility").id)
        with self.assertRaises(PermissionError):
            self.act(CONFIRM)
        self.assertFalse(self.book.bookings)

    def test_change_site_or_selection_requires_a_fresh_review(self):
        self.select()
        self.switch("site-B")
        self.act("series")
        self.assertNotIn("Review available visits", self.page())
        with self.assertRaises(PermissionError):
            self.select("B1")
        self.open_series()
        self.select(action="preview")
        with self.assertRaises(PermissionError):
            self.example.decide(CONFIRM)
        self.assertFalse(self.book.bookings)

    def test_discharge_one_minute_before_visit_end_requires_review(self):
        self.lab.roster.discharge("ends", self.lab.original_period("A", "A4"),
                                  at=self.lab.now + timedelta(days=9, hours=1, minutes=44))
        self.select(action="preview")
        wed = self.lab.occurrences()[1]
        self.assertEqual((wed.status, wed.reason), ("pending", "Resident service needs review."))
        self.select()
        self.act(CONFIRM)
        self.assertEqual([v.need.day for v in self.book.bookings], [NEXT_DAY])

    def test_every_fourth_monday_and_capacity_after_transfer(self):
        self.select(pattern=2)
        self.act(CONFIRM)
        self.assertEqual([v.need.day for v in self.book.bookings],
                         [NEXT_DAY + timedelta(weeks=w) for w in (0, 4, 8)])
        remaining = self.book.remaining
        self.switch("planner")
        self.act("transfer")
        self.act("standing")
        self.assertIn("Held for review</span><b>3", self.page())
        self.switch(WILLOW)
        self.act("calendar")
        self.assertNotIn("Resident A4", self.page())
        self.assertEqual(self.book.remaining, remaining)

    def test_recurring_visits_do_not_remove_a_current_wednesday_booking(self):
        self.switch("planner")
        self.act("publication")
        self.act("publish", departure=["office"], mode=["fixed"], travel=["normal"])
        self.switch(WILLOW)
        self.act("calendar")
        self.act("reserve", visit=["A1"])
        self.act("prepare")
        self.act("back")
        self.act("series")
        self.select("A1")
        self.act(CONFIRM)
        self.assertIn("Wed Jan 06", self.page())
        self.assertIn("Mon Jan 11", self.page())
        self.act("collect")
        self.assertIn("Saved list unavailable", self.page())
        self.act("back")
        self.assertIn("Booked · Wed Jan 06", self.page())

    def test_practice_access_must_cover_the_last_actual_segment(self):
        self.switch("planner")
        self.act("standing")
        self.example.book = None
        last_end = NOW + timedelta(days=63, hours=3, minutes=30)
        for i, expiry in enumerate((NOW + timedelta(days=5), last_end - timedelta(minutes=1), last_end)):
            staff = self.lab.access("staff")
            self.lab.store.revoke(staff.id)
            self.lab.store.add_login(ACTOR, PRACTICE, "staff", staff.subject, operations=staff.operations,
                                     evidence=f"grant-{i}", expires_at=expiry)
            self.switch("planner")
            self.act("standing")
            if expiry < last_end:
                self.assertNotIn("Publish standing rounds", self.page())
                with self.assertRaises(PermissionError):
                    self.act(PUBLISH)
                self.assertIsNone(self.example.book)
        self.act(PUBLISH)
        self.assertEqual(self.example.book.remaining[-1].day, last_end.date())

    def test_publishing_omits_elapsed_departures(self):
        self.switch("planner")
        self.act("standing")
        self.example.book = None
        self.lab.now = NOW + timedelta(days=14, hours=1, minutes=1)
        self.act(PUBLISH)
        self.assertTrue(all(s.day > self.lab.now.date() for s in self.example.book.remaining))

    def readmit(self):
        self.lab.roster.discharge("depart", self.lab.original_period("A", "A1"), at=NOW)
        self.lab.roster.admit("back", ServicePeriod(PRACTICE, "operator-A", "A", "A1", NOW))

    def test_readmission_allows_a_fresh_review_and_preserves_the_old_holds(self):
        self.select("A1")
        self.act(CONFIRM)
        self.readmit()
        self.open_series()
        self.assertIn(DATES, self.page())
        self.select("A1")
        self.assertIn("09:45 – 10:00", self.page())
        self.act(CONFIRM)
        self.assertEqual(len(self.book.bookings), 8)
        self.assertNotIn("09:30", self.page())
        self.assertEqual(len(self.lab.wednesday.existing()), 4)

    def test_readmission_during_roster_lookup_discards_the_old_preview(self):
        residents = self.lab.roster.residents

        def refresh(*args):
            self.readmit()
            return residents(*args)

        with patch.object(self.lab.roster, "residents", refresh):
            with self.assertRaises(PermissionError):
                self.page()

    def test_readmission_during_final_roster_read_hides_the_old_series(self):
        self.select("A1")
        self.act(CONFIRM)
        self.act("back")
        residents = self.lab.roster.residents
        reads = []

        def refresh(*args):
            reads.append(True)
            if len(reads) == 2:
                self.readmit()
            return residents(*args)

        with patch.object(self.lab.roster, "residents", refresh):
            page = self.page()
        self.assertNotIn("Next in series", page)
        self.assertIn("2 requests", page)

    def check_late_change(self, change):
        self.select()
        remaining = self.book.remaining
        schedule = self.example.schedule
        covered = self.book._covered

        def refresh():
            rows = schedule()
            change()
            return rows

        def final_read(segments):
            with patch.object(self.example, "schedule", refresh):
                return covered(segments)

        with patch.object(self.book, "_covered", side_effect=final_read) as checked:
            with self.assertRaises(PermissionError):
                self.act(CONFIRM)
            checked.assert_called_once()
        self.assertEqual(self.book.remaining, remaining)
        self.assertFalse(self.book.bookings)

    def test_transfer_during_final_coverage_lookup_does_not_commit(self):
        period = self.lab.original_period("A", "A4")
        self.check_late_change(lambda: self.lab.roster.transfer("move", period, "operator-B", "B", at=NOW))

    def test_revoke_during_final_coverage_lookup_does_not_commit(self):
        grant = self.lab.access("facility")
        self.check_late_change(lambda: self.lab.store.revoke(grant.id))

    def test_reselect_during_final_coverage_lookup_requires_new_review(self):
        grant = self.lab.access("facility")

        def reselect():
            self.lab.selection = self.lab.session.switch(grant.id)

        self.check_late_change(reselect)

    def test_late_leave_for_first_day_prevents_the_entire_selection(self):
        self.select()
        original = self.book.remaining
        authorize = self.book._authorize
        calls = []

        def late_leave(*args):
            calls.append(args[1].day)
            if len(calls) == 8:
                self.example.leave.add((self.example.provider, NEXT_DAY))
            return authorize(*args)

        with patch.object(self.book, "_authorize", late_leave):
            with self.assertRaises(PermissionError):
                self.act(CONFIRM)
        self.assertEqual(self.book.remaining, original)
        self.assertFalse(self.book.bookings)

    def test_leave_after_booking_marks_the_visit_for_review_without_releasing_time(self):
        self.select()
        self.act(CONFIRM)
        remaining = self.book.remaining
        self.act("prepare")
        self.example.leave.add((self.example.provider, NEXT_DAY))
        self.act("collect")
        self.assertIn("Saved list unavailable", self.page())
        self.assertNotIn("Mon Jan 11, 09:30", self.page())
        self.assertEqual(len(self.lab.wednesday.existing()), 3)
        self.act("back")
        self.assertIn("Next in series · Wed Jan 13", self.page())
        self.act("series")
        self.select(action="preview")
        self.assertEqual(self.lab.occurrences()[0].status, "pending")
        self.switch("planner")
        self.act("standing")
        self.assertIn("Held for review</span><b>1", self.page())
        self.assertEqual(self.book.remaining, remaining)

    def test_roster_shows_next_date_and_preserves_an_independent_request(self):
        self.select()
        self.act(CONFIRM)
        self.act("back")
        self.assertIn("Next in series · Mon Jan 11", self.page())
        self.act("submit", resident=["A4"])
        self.assertIn("4 requests", self.page())
        self.assertIn("Next in series · Mon Jan 11", self.page())

    def test_duplicate_and_conflicting_requests_do_not_hide_other_dates(self):
        self.select("A1")
        self.act(CONFIRM)
        self.act("back")
        self.lab.schedule.add_to_rounds(ACTOR, "A", [
            groups.Need("A1", "checkup", 15, day=NEXT_DAY),
            groups.Need("A1", "checkup", 30, day=NEXT_DAY + timedelta(days=2))])
        self.act("series")
        rows = self.lab.occurrences()
        self.assertEqual(rows[0].status, "existing")
        self.assertEqual(rows[1].reason, "Request details need review.")
        self.assertEqual(rows[-1].status, "existing")
        self.assertEqual(len(self.book.bookings), 4)

    def test_new_duration_applies_only_to_unbooked_dates(self):
        self.select("A1", skip=[JAN_13])
        self.act(CONFIRM)
        self.lab.operations.duration.override = 30
        self.open_series()
        monday, wednesday = self.lab.occurrences()[:2]
        self.assertEqual((monday.status, monday.need.minutes), ("existing", 15))
        self.assertEqual((wednesday.status, wednesday.need.minutes), ("available", 30))

    def test_facility_cannot_republish_or_reset_used_time(self):
        self.select()
        self.act(CONFIRM)
        with self.assertRaises(PermissionError):
            self.example.staff_action(PUBLISH)
        self.switch("planner")
        self.act("standing")
        with self.assertRaises(PermissionError):
            self.act(PUBLISH)
        self.assertIs(self.example.book, self.book)
        self.assertEqual(len(self.book.bookings), 4)
