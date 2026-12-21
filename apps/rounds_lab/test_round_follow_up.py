"""One dated request for a seen visit. No direct booking or clinical write."""
from datetime import date, datetime, timezone
from unittest import TestCase
from unittest.mock import patch

from open_practice.group_scheduling import Need
from open_practice.recurring_rounds import Occurrence
from test_closeout import CONFIRM, NO_HOLD_CHANGE, REMAINING, REVIEW, WRAP, ClosedMonday
from test_onsite import END_A1, READY_A1, READY_A4, START_A1
from test_day import WILLOW
from test_rebook import BOOK, OFFER


FIRST = date(2027, 2, 8)
NEXT = date(2027, 3, 8)
REQUEST = "Request follow-up for A4 · Mon Feb 08"
PENDING = "Pending · Mon Feb 08 · 15 min"


class FollowUpTests(ClosedMonday, TestCase):
    def close(self, wrap=False):
        self.missed_visit()
        if wrap:
            self.click(WRAP)
        self.review()
        self.click(CONFIRM)

    def test_seen_only_after_close_and_no_slot_or_hold_consumed(self):
        self.missed_visit()
        self.assertNotIn(REQUEST, self.page())
        self.review()
        self.assertNotIn(REQUEST, self.page())
        self.click(CONFIRM)
        self.assertNotIn("Request follow-up for A1", self.page())
        closed = self.day.onsite.closeout.closed
        token = self.control(REQUEST)
        before = self.lab.requests("A")
        route = self.lab.routes()
        self.act(token)
        with self.assertRaises(PermissionError):
            self.act(token)
        added = self.lab.requests("A")[-1]
        self.assertEqual((added.patient, added.day, added.provider, added.minutes),
                         ("A4", FIRST, self.lab.standing.provider, 15))
        self.assertEqual(self.lab.requests("A"), before + (added,))
        self.assertEqual(route, self.lab.routes())
        self.assertEqual(self.day.onsite.closeout.closed, closed)
        self.assertIn(PENDING, self.page())
        self.assertNotIn(REQUEST, self.page())
        self.assertIn(REMAINING, self.page())
        self.assertIn(NO_HOLD_CHANGE, self.page())
        self.assert_unchanged()

    def test_wrapped_visit_visible_as_pending_and_missed_resident_can_still_book(self):
        self.close(wrap=True)
        self.click(REQUEST)
        self.switch(WILLOW)
        roster = self.page()
        self.assertIn("60 estimated minutes", roster)
        self.assertIn(PENDING, roster)
        for private in ("follow-up-", "Follow-up requests", "Request follow-up", "Wrapped", "Documentation"):
            self.assertNotIn(private, roster)
        self.facility_board()
        self.assertNotIn(PENDING, self.page())
        self.click(OFFER)
        self.click(BOOK)
        self.assertEqual(self.book.bookings[-1].need.patient, "A1")
        self.staff_board()
        self.assertIn(PENDING, self.page())
        self.assertIn(NO_HOLD_CHANGE, self.page())

    def test_new_request_on_offered_day_invalidates_choice(self):
        self.close()
        token = self.control(REQUEST)
        other = Need("A4", "separate", 30, FIRST)
        self.lab.schedule.add_to_rounds(self.lab.actor, "A", (other,))
        with self.assertRaises(PermissionError):
            self.act(token)
        self.assertIn("Request follow-up for A4 · Mon Mar 08", self.page())
        self.assertEqual(self.lab.requests("A")[-1], other)
        self.assert_unchanged()

    def test_neighboring_request_during_search_blocks_the_old_action(self):
        self.close()
        token = self.control(REQUEST)
        schedule = self.lab.schedule
        original = schedule.demand
        other = Need("A4", "separate", 30, date(2027, 2, 9))

        def competing(actor, site):
            prior = original(actor, site)
            schedule.add_to_rounds(actor, site, (other,))
            return prior

        with patch.object(schedule, "demand", competing), self.assertRaises(ValueError):
            self.act(token)
        self.assertEqual([n for n in self.lab.requests("A") if n.patient == "A4"], [other])
        self.assertIn("Request follow-up for A4 · Mon Mar 08", self.page())
        self.assert_unchanged()

    def test_service_ending_during_second_admission_read_prevents_request(self):
        self._discharge_during_request(2)

    def test_service_ending_during_final_admission_read_prevents_request(self):
        self._discharge_during_request(3)

    def test_service_ending_exactly_at_visit_end_still_covers_the_whole_visit(self):
        self.close()
        token = self.control(REQUEST)
        self.lab.roster.discharge("boundary", self.lab.original_period("A", "A4"),
                                  at=datetime(2027, 2, 8, 9, 45, tzinfo=timezone.utc))
        self.act(token)
        self.assertIn(PENDING, self.page())
        self.assert_unchanged()

    def _discharge_during_request(self, lookup):
        self.close()
        token = self.control(REQUEST)
        schedule = self.lab.schedule
        original = schedule._check_demand
        reads = 0

        def discharge(actor, site, staged):
            nonlocal reads
            reads += 1
            if reads == lookup:
                self.lab.roster.discharge("late", self.lab.original_period("A", "A4"),
                                          at=datetime(2027, 2, 8, 9, 40, tzinfo=timezone.utc))
            original(actor, site, staged)

        with patch.object(schedule, "_check_demand", discharge), self.assertRaises(PermissionError):
            self.act(token)
        self.assertGreaterEqual(reads, lookup)
        self.assertFalse(any(n.patient == "A4" for n in self.lab.requests("A")))
        self.assert_unchanged()

    def test_recurring_commit_rechecks_follow_up_after_resolving_preview(self):
        self.close()
        self.switch(WILLOW)
        self.act("series")
        standing = self.lab.standing
        self.lab.act("review-series", {"subject": ["A4"], "cadence": ["Every fourth Monday"]})
        resolve = standing.review.resolve

        def competing(*args):
            result = resolve(*args)
            need = Need("A4", "follow-up-existing", 15, FIRST, standing.provider)
            self.lab.schedule.add_to_rounds(self.lab.actor, "A", (need,))
            return result

        with patch.object(standing.review, "resolve", competing), self.assertRaises(PermissionError):
            self.act("book-series")
        self.assert_unchanged()

    def test_new_reservation_after_snapshot_invalidates_request(self):
        self.close()
        token = self.control(REQUEST)
        snapshot = self.book.snapshot

        def concurrent_booking():
            result = snapshot()
            window = next(s for s in result[0] if s.day == FIRST)
            row = Occurrence(Need("A4", "checkup", 15, FIRST), "available", "", window)
            # Represent a separate shift committing against the same published calendar.
            with patch.object(self.book, "_authorize", return_value=True), \
                    patch.object(self.book, "_covered", return_value=True):
                self.book.confirm("shift", (row,), self.lab.original_period("A", "A4").start, "new")
            return result

        with patch.object(self.book, "snapshot", concurrent_booking), self.assertRaises(PermissionError):
            self.act(token)
        self.assertFalse(any(n.patient == "A4" for n in self.lab.requests("A")))
        self.assertEqual(len(self.book.bookings), len(self.booked) + 1)
        self.assertIn("Request follow-up for A4 · Mon Mar 08", self.page())

    def test_two_visits_for_one_resident_have_distinct_buttons(self):
        day = self.lab.standing.start
        row = Occurrence(Need("A1", "extra", 15, day), "available", "", self.book.remaining[0])
        self.book.confirm(self.lab.actor, (row,), self.lab.original_period("A", "A1").start, "extra")
        self.arrive(READY_A1, READY_A4, "Mark A1 ready at 10:00")
        for step in (START_A1, END_A1, "Start A4 at 10:00 AM", "End A4 at 10:15 AM",
                     "Start A1 at 10:15 AM", "End A1 at 10:30 AM", REVIEW, CONFIRM):
            self.click(step)
        with patch.object(self.lab.standing, "_windows", wraps=self.lab.standing._windows) as reads:
            page = self.page()
            self.assertEqual(reads.call_count, 1)
        self.assertIn("Request follow-up for A1 · 09:30 · Mon Feb 08", page)
        self.click("Request follow-up for A1 · 10:00 · Mon Feb 08")
        added = self.lab.requests("A")[-1]
        self.assertEqual(added.reference, "follow-up-" + self.day.onsite.run.visits[-1].start.isoformat())
        self.assertIn("Request follow-up for A1 · 09:30 · Mon Mar 08", self.page())

    def test_coverage_change_never_writes_unreviewed_date(self):
        self.close()
        before = self.lab.requests("A")
        token = self.control(REQUEST)
        self.lab.standing.leave.add((self.lab.standing.provider, FIRST))
        with self.assertRaises(PermissionError):
            self.act(token)
        self.assertIn("Mon Mar 08", self.page())
        self.lab.standing.leave.add((self.lab.standing.provider, NEXT))
        self.assertIn("No eligible date", self.page())
        self.assertEqual(self.lab.requests("A"), before)
        self.assert_unchanged()

    def test_discharge_during_proposed_visit_stops_request(self):
        self.close()
        token = self.control(REQUEST)
        self.lab.roster.discharge("leave", self.lab.original_period("A", "A4"),
                                  at=datetime(2027, 2, 8, 9, 40, tzinfo=timezone.utc))
        with self.assertRaises(PermissionError):
            self.act(token)
        self.assertIn("No eligible date", self.page())
        self.assert_unchanged()

    def test_transfer_hides_pending_request_and_does_not_reassign(self):
        self.close()
        self.click(REQUEST)
        self.lab.simulate_transfer()
        self.assertEqual(self.lab.held[-1].day, FIRST)
        self.assertFalse(any(n.patient == "A4" for site in "AB" for n in self.lab.requests(site)))
        self.switch(WILLOW)
        self.assertNotIn(PENDING, self.page())
        self.assert_unchanged()

    def test_old_control_fails_after_switching_accounts(self):
        self.close()
        token = self.control(REQUEST)
        self.facility_board()
        with self.assertRaises(PermissionError):
            self.act(token)
        self.assertFalse(any(n.patient == "A4" for n in self.lab.requests("A")))
        self.assert_unchanged()

    def test_revoked_clinician_cannot_request(self):
        self.close()
        token = self.control(REQUEST)
        self.lab.store.revoke(self.day.clinician.id)
        with self.assertRaises(PermissionError):
            self.act(token)
        self.assert_unchanged()

    def test_later_recurring_preview_keeps_dated_follow_up_pending(self):
        self.close()
        self.click(REQUEST)
        self.switch(WILLOW)
        self.act("series")
        self.lab.resident = "A4"
        self.lab.cadence = "Every fourth Monday"
        by_date = {row.need.day: row for row in self.lab.standing.occurrences()}
        self.assertEqual(by_date[FIRST].status, "pending")
        self.assertIsNone(by_date[FIRST].segment)
        self.assertEqual(by_date[NEXT].status, "available")
        self.assert_unchanged()
