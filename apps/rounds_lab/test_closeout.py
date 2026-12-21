"""Reconcile the same booked visits across the clinician and facility boards."""
import re
from unittest import TestCase
from unittest.mock import patch

from day_example import OPEN_DAY
from test_day import READY_A1, WILLOW
from test_onsite import (AWAY_A1, END_A1, END_A4, FINISH_A1, READY_A4, RESIDENT_A4, RETURN_A1,
                         SKIP_A1, START_A1, START_A4, OnSiteMonday)

REVIEW = "Review closeout"
CONFIRM = "Confirm closeout"
CLOSED = "Monday round closed"
REVISE = "Back to visits"
WRAP = "Wrap A4 · 09:45"
QUEUED = "Needs scheduling"
OWNER = "Documentation · Dr. Lee"
REASON = "Queue · Resident unavailable"
NO_HOLD_CHANGE = "Billing holds preserved</span><b>2"
REMAINING = "Still to schedule</span><b>15 min"
STAFF_ONLY = (CLOSED, REASON, OWNER, "Billing", "Wrapped", "Simulated contact", "onsite-")


class ClosedMonday(OnSiteMonday):
    def missed_visit(self):
        self.arrive(AWAY_A1, READY_A4)
        self.click(SKIP_A1)
        self.click(START_A4)
        self.click(END_A4)

    def reasons(self):
        key, = re.findall(r'<select name="(missed-[^"]+)">', self.page())
        return {key: ["away"]}

    def review(self):
        fields = self.reasons()
        self.lab.act(self.control(REVIEW), fields)


class MondayCloseoutTests(ClosedMonday, TestCase):
    def test_preview_assigns_nothing_and_confirm_preserves_both_holds(self):
        self.missed_visit()
        self.review()
        desk = self.day.onsite
        actor = self.day.clinician.id
        self.assertIsNone(desk.session.report(actor))
        self.assertEqual([v.status for v in desk.session.clinician_view(actor)], ["skipped", "seen"])
        for expected in (REMAINING, REASON, OWNER, NO_HOLD_CHANGE, "Booked patient time</span><b>30 min",
                         "Simulated contact</span><b>15 min"):
            self.assertIn(expected, self.page())
        confirm = self.control(CONFIRM)
        self.act(confirm)
        self.assertIn(CLOSED, self.page())
        self.assertNotIn(WRAP, self.page())
        self.assertNotIn(CONFIRM, self.page())
        report = desk.session.report(actor)
        self.assertEqual((report.total, report.seen, report.wrapped, report.holds), (2, 1, 0, 2))
        self.assertEqual(report.outstanding[0].owner, "Dr. Lee")
        self.assertEqual(report.returned[0].reason, "Resident unavailable")
        with self.assertRaises(PermissionError):
            self.act(confirm)
        self.assertEqual(desk.session.report(actor), report)
        self.assert_unchanged()

    def test_facility_sees_outcome_only_and_next_occurrence_advances(self):
        self.missed_visit()
        self.click(WRAP)
        self.review()
        self.click(CONFIRM)
        self.assertIn("Wrapped</span><b>1", self.page())
        self.assertNotIn(OWNER, self.page())
        self.facility_board()
        for hidden in STAFF_ONLY + ("Mark A1", "Mark A4"):
            self.assertNotIn(hidden, self.page())
        self.assertIn(QUEUED, self.page())
        self.assertIn("<b>Seen</b>", self.page())
        self.act("back")
        self.assertIn("Resident A1 · Needs scheduling", self.page())
        self.assertIn("Resident A4 · Seen", self.page())
        self.assertIn("Wed Jan 13", self.page())
        self.act("back")
        self.assertNotIn("Next in series · Mon Jan 11", self.page())
        self.assertEqual(self.page().count("Next in series · Wed Jan 13"), 2)
        self.staff_board()
        self.assertIn(CLOSED, self.page())
        self.assert_unchanged()

    def test_missing_duplicate_or_extra_reasons_cannot_return_a_visit(self):
        self.missed_visit()
        key, = self.reasons()
        for bad in ({}, {key: ["unknown"]}, {key: ["away", "later"]},
                    {key: ["away"], "missed-other": ["away"]}):
            action = self.control(REVIEW)
            with self.assertRaises(ValueError):
                self.lab.act(action, bad)
            self.assertNotIn(CONFIRM, self.page())
        self.assert_unchanged()

    def test_edit_and_wrap_retires_the_old_confirmation(self):
        self.missed_visit()
        self.review()
        confirm = self.control(CONFIRM)
        self.click(REVISE)
        self.click(WRAP)
        with self.assertRaises(PermissionError):
            self.act(confirm)
        self.review()
        self.assertNotIn(OWNER, self.page())
        self.click(CONFIRM)
        self.assertIn(NO_HOLD_CHANGE, self.page())

    def test_unfinished_visit_and_active_contact_cannot_close(self):
        self.arrive(READY_A1)
        self.assertNotIn(REVIEW, self.page())
        self.click(START_A1)
        self.assertNotIn(REVIEW, self.page())
        self.click(END_A1)
        self.assertNotIn(REVIEW, self.page())
        self.assert_unchanged()

    def test_switching_accounts_drops_review_and_resident_can_still_return(self):
        self.missed_visit()
        self.review()
        old = self.control(CONFIRM)
        self.facility_board()
        self.assertNotIn(QUEUED, self.page())
        with self.assertRaises(PermissionError):
            self.act(old)
        self.click(READY_A1)
        self.staff_board()
        self.assertNotIn(CONFIRM, self.page())
        with self.assertRaises(PermissionError):
            self.act(old)
        self.click(RETURN_A1)
        self.click(FINISH_A1)
        self.click(REVIEW)
        self.click(CONFIRM)
        self.assertIn("Still to schedule</span><b>0 min", self.page())
        self.assertIn("Simulated contact</span><b>30 min", self.page())
        self.assertIn("Visits seen</span><b>2 of 2", self.page())
        self.assert_unchanged()

    def test_transfer_blocks_stale_confirmation_and_private_report(self):
        self.missed_visit()
        self.review()
        old = self.control(CONFIRM)
        self.lab.simulate_transfer()
        with self.assertRaises(PermissionError):
            self.act(old)
        page = self.page()
        self.assertNotIn(RESIDENT_A4, page)
        self.assertNotIn(OWNER, page)
        self.assertNotIn(CONFIRM, page)
        self.assertIn("must reconcile", page)
        self.assert_unchanged()

    def test_transfer_during_outcomes_filters_the_first_response(self):
        for mode in ("standing", "combined", "roster"):
            with self.subTest(mode=mode):
                self.setUp()
                if mode == "combined":
                    self.switch("planner")
                    self.act("publication")
                    self.lab.act("publish", {"departure": ["office"], "mode": ["fixed"], "travel": ["normal"]})
                    self.calendar()
                self.missed_visit()
                self.review()
                self.click(CONFIRM)
                self.switch(WILLOW)
                if mode != "roster":
                    self.act("calendar")
                read = self.day.readiness.outcomes

                def transfer(session, selection):
                    self.lab.roster.transfer("move", self.lab.original_period("A", "A4"),
                                             "operator-B", "B", at=self.lab.now)
                    return read(session, selection)

                with patch.object(self.day.readiness, "outcomes", transfer):
                    page = self.page()
                self.assertNotIn(RESIDENT_A4, page)
                self.assertIn("Resident A1", page)

    def test_reason_persists_across_contact_and_a_second_skip(self):
        selected = '<option value="away" selected>'
        self.arrive(AWAY_A1, READY_A4)
        self.click(SKIP_A1)
        fields = self.reasons()
        self.lab.act(self.control(START_A4), fields)
        self.click(END_A4)
        self.assertIn(selected, self.page())

        self.setUp()
        self.arrive(AWAY_A1)
        self.click(SKIP_A1)
        fields = self.reasons()
        self.lab.act(self.control("Skip A4 for now"), fields)
        self.assertIn(selected, self.page())
        review = self.control(REVIEW)
        with self.assertRaises(ValueError):
            self.lab.act(review, fields)
        self.assertIn(selected, self.page())

    def test_wrap_and_revise_preserve_the_selected_reason(self):
        self.missed_visit()
        fields = self.reasons()
        self.lab.act(self.control(WRAP), fields)
        selected = '<option value="away" selected>'
        self.assertIn(selected, self.page())
        self.lab.act(self.control(REVIEW), fields)
        self.click(REVISE)
        self.assertIn(selected, self.page())

    def test_sole_monday_transfer_preserves_other_residents_next_booking(self):
        self.book_pair(skip_monday_for_first=True)
        self.arrive()
        self.lab.simulate_transfer()
        self.switch(WILLOW)
        self.assertIn("Next in series · Wed Jan 13, 09:30", self.page())
        self.assertNotIn(RESIDENT_A4, self.page())

    def test_replacement_facility_grant_without_coordination_cannot_read_outcomes(self):
        self.missed_visit()
        self.review()
        self.click(CONFIRM)
        self.switch(WILLOW)
        grant = self.lab.access("facility")
        self.lab.store.revoke(grant.id)
        self.lab.store.add_login(self.lab.actor, grant.practice, "facility", grant.subject, site=grant.site,
                                 evidence="calendar-only", operations={"roster", "schedule"})
        self.switch(WILLOW)
        self.assertNotIn("Next in series · Mon Jan 11", self.page())
        self.act("calendar")
        self.assertNotIn(QUEUED, self.page())
        self.assertNotIn("· Seen", self.page())
        with self.assertRaises(PermissionError):
            self.act(OPEN_DAY)
