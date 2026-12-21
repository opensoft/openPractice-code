"""Rebook only returned visits using the facility's shared standing capacity."""
import re
from datetime import date, datetime, timezone
from unittest import TestCase
from unittest.mock import patch

from open_practice.group_scheduling import Need
from open_practice.recurring_rounds import Occurrence
from day_example import OPEN_DAY
from test_closeout import (CONFIRM, NO_HOLD_CHANGE, OWNER, REASON, REMAINING, REVIEW,
                           STAFF_ONLY, ClosedMonday)
from test_onsite import SKIP_A1

OFFER = "Review replacement for A1 · 09:30"
BOOK = "Confirm replacement"
PROPOSED = "A1 · Mon Feb 08, 09:30 – 09:45 · Dr. Lee"
FIRST = date(2027, 2, 8)
NEXT = date(2027, 3, 8)
DONE = "Still to schedule</span><b>0 min"
RETURNED = "Returned at closeout</span><b>15 min"
HELD = "Replacement on hold"


class RebookingTests(ClosedMonday, TestCase):
    def close(self):
        self.missed_visit()
        self.review()
        self.click(CONFIRM)
        self.facility_board()

    def preview(self):
        self.close()
        self.click(OFFER)
        self.assertIn(PROPOSED, self.page())
        return self.control(BOOK)

    def withdraw(self, day=FIRST):
        self.lab.standing.leave.add((self.lab.standing.provider, day))

    def test_confirm_once_keeps_history_and_advances_only_the_chosen_window(self):
        confirm = self.preview()
        for hidden in STAFF_ONLY:
            self.assertNotIn(hidden, self.page())
        self.assert_unchanged()
        report = self.day.onsite.closeout.closed
        self.act(confirm)
        with self.assertRaises(PermissionError):
            self.act(confirm)
        self.assertIn("Rebooked", self.page())
        self.assertNotIn(OFFER, self.page())
        self.assertEqual(self.book.bookings[:-1], self.booked)
        replacement = self.book.bookings[-1]
        self.assertEqual((replacement.need.patient, replacement.need.day, replacement.start, replacement.end),
                         ("A1", FIRST, 570, 585))
        before = {s.day: s for s in self.capacity}
        changed = [s for s in self.book.remaining if before[s.day] != s]
        new, = changed
        self.assertEqual((new.day, new.start, new.minutes), (FIRST, 585, before[FIRST].minutes - 15))
        self.act("back")
        for line in ("Resident A1 · Rebooked", PROPOSED.split(" · ", 1)[1], "Wed Jan 13, 09:30 – 09:45 · Dr. Lee"):
            self.assertIn(line, self.page())
        self.staff_board()
        for line in (RETURNED, DONE, NO_HOLD_CHANGE, OWNER, "Rebooked · Resident unavailable"):
            self.assertIn(line, self.page())
        self.assertNotIn(REASON, self.page())
        self.assertEqual(report, self.day.onsite.closeout.closed)

    def test_dismiss_or_leave_preview_never_reserves_and_invalidates_confirmation(self):
        confirm = self.preview()
        self.click("Keep waiting")
        with self.assertRaises(PermissionError):
            self.act(confirm)
        self.click(OFFER)
        confirm = self.control(BOOK)
        self.act("back")
        self.act(OPEN_DAY)
        with self.assertRaises(PermissionError):
            self.act(confirm)
        self.assertIn(OFFER, self.page())
        self.assert_unchanged()

    def test_another_booking_requires_a_new_review_of_shifted_time(self):
        stale = self.preview()
        slot = next(s for s in self.book.remaining if s.day == FIRST)
        row = Occurrence(Need("A2", "checkup", 15, FIRST), "available", "", slot)
        self.book.confirm(self.lab.actor, (row,), self.lab.original_period("A", "A2").start, "another")
        with self.assertRaises(PermissionError):
            self.act(stale)
        self.assertEqual(len(self.book.bookings), len(self.booked) + 1)
        self.assertIn("A1 · Mon Feb 08, 09:45 – 10:00", self.page())
        self.click(OFFER)
        self.click(BOOK)
        self.assertEqual(self.book.bookings[-1].start, 585)

    def test_leave_before_confirmation_offers_next_date_or_keeps_visit_queued(self):
        stale = self.preview()
        self.withdraw()
        with self.assertRaises(PermissionError):
            self.act(stale)
        self.assertIn("Mon Mar 08", self.page())
        self.withdraw(NEXT)
        self.assertIn("No eligible time · Still queued", self.page())
        self.assertNotIn(OFFER, self.page())
        self.staff_board()
        self.assertIn(REMAINING, self.page())
        self.assert_unchanged()

    def test_withdrawn_coverage_after_booking_restores_demand_without_a_duplicate(self):
        self.act(self.preview())
        self.withdraw()
        self.assertIn(HELD, self.page())
        self.assertNotIn(OFFER, self.page())
        self.staff_board()
        self.assertIn(REMAINING, self.page())
        self.assertIn(HELD, self.page())
        self.lab.standing.leave.remove((self.lab.standing.provider, FIRST))
        self.assertIn(DONE, self.page())
        self.assertEqual(len(self.book.bookings), len(self.booked) + 1)

    def test_new_dated_demand_blocks_the_offered_time_without_consuming_the_request(self):
        stale = self.preview()
        dated = Need("A1", "checkup", 30, day=FIRST)
        self.lab.schedule.add_to_rounds(self.lab.actor, "A", [dated])
        with self.assertRaises(PermissionError):
            self.act(stale)
        self.assert_unchanged()
        self.assertIn("Mon Mar 08", self.page())
        self.assertIn(dated, self.lab.schedule.demand(self.lab.actor, "A"))

    def test_staff_summary_uses_only_the_authorized_board_snapshot(self):
        self.act(self.preview())
        self.staff_board()
        with patch.object(self.book, "replacement", wraps=self.book.replacement) as read:
            self.assertIn(DONE, self.page())
        read.assert_called_once()

    def test_revocation_during_staff_outcome_lookup_withholds_report(self):
        self.act(self.preview())
        self.staff_board()
        lookup = self.book.replacement

        def revoke(original):
            self.lab.store.revoke(self.day.clinician.id)
            return lookup(original)

        with patch.object(self.book, "replacement", revoke), self.assertRaises(PermissionError):
            self.page()

    def test_transfer_during_outcome_lookup_withholds_report(self):
        self.act(self.preview())
        self.staff_board()
        lookup = self.book.replacement

        def transfer(original):
            self.lab.roster.transfer("move", self.lab.original_period("A", "A4"), "operator-B", "B", at=self.lab.now)
            return lookup(original)

        with patch.object(self.book, "replacement", transfer), self.assertRaises(PermissionError):
            self.page()

    def test_discharge_during_coverage_read_restores_outstanding_time_immediately(self):
        self.act(self.preview())
        self.staff_board()
        schedule = self.lab.standing.schedule

        def discharge(only=None):
            if only == FIRST:
                self.lab.roster.discharge("depart", self.lab.original_period("A", "A1"),
                                          at=datetime(2027, 2, 8, 9, 40, tzinfo=timezone.utc))
            return schedule(only)

        with patch.object(self.lab.standing, "schedule", discharge):
            page = self.page()
        self.assertIn(HELD, page)
        self.assertIn(REMAINING, page)

    def test_changed_duration_blocks_stale_confirmation(self):
        stale = self.preview()
        self.lab.operations.duration.override = 30
        with self.assertRaises(PermissionError):
            self.act(stale)
        self.assertNotIn(OFFER, self.page())
        self.assert_unchanged()

    def test_discharge_during_the_new_visit_prevents_confirmation(self):
        stale = self.preview()
        self.lab.roster.discharge("depart", self.lab.original_period("A", "A1"),
                                  at=datetime(2027, 2, 8, 9, 40, tzinfo=timezone.utc))
        with self.assertRaises(PermissionError):
            self.act(stale)
        self.assertNotIn(OFFER, self.page())
        self.assert_unchanged()

    def test_revoked_coordinator_cannot_confirm_a_review(self):
        stale = self.preview()
        grant = self.lab.wednesday.facility_access()
        self.lab.store.revoke(grant.id)
        with self.assertRaises(PermissionError):
            self.act(stale)
        self.assert_unchanged()

    def test_transfer_out_of_willow_blocks_prepared_action(self):
        stale = self.preview()
        self.lab.roster.transfer("move", self.lab.original_period("A", "A1"), "operator-B", "B", at=self.lab.now)
        with self.assertRaises(PermissionError):
            self.act(stale)
        self.assert_unchanged()

    def test_two_missed_visits_are_reviewed_separately_against_remaining_capacity(self):
        self.arrive()
        self.click(SKIP_A1)
        self.click("Skip A4 for now")
        keys = re.findall(r'<select name="(missed-[^"]+)">', self.page())
        self.assertEqual(len(keys), 2)
        self.lab.act(self.control(REVIEW), {key: ["away"] for key in keys})
        self.click(CONFIRM)
        self.facility_board()
        self.click(OFFER)
        self.click(BOOK)
        self.assertIn("A4 · Mon Feb 08, 09:45 – 10:00", self.page())
        self.staff_board()
        self.assertIn(REMAINING, self.page())
        self.facility_board()
        self.click("Review replacement for A4 · 09:45")
        self.click(BOOK)
        self.staff_board()
        self.assertIn(DONE, self.page())
        self.assertIn("Returned at closeout</span><b>30 min", self.page())
        self.assertEqual([b.start for b in self.book.bookings[-2:]], [570, 585])
