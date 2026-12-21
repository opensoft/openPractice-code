"""One set of booked Monday visits, from arrival through simulated contact."""
from datetime import timedelta
from unittest import TestCase

from open_practice.group_scheduling import Need
from open_practice.recurring_rounds import Occurrence

from day_example import OPEN_DAY
from lab import NEXT_DAY, NOW, PRACTICE
from test_day import BookedMonday, KIM_LATE, LEE_LATE, READY_A1

LATE_ARRIVAL = "Dr. Lee arrived at 9:40 AM"
AWAY_A1 = "Mark A1 unavailable at 09:30"
READY_A4 = "Mark A4 ready at 09:45"
START_LABEL = "Start A1"
START_A1 = f"{START_LABEL} at 9:45 AM"
START_A4 = "Start A4 at 9:45 AM"
END_A1 = "End A1 at 10:00 AM"
END_A4 = "End A4 at 10:00 AM"
RETURN_A1 = "Return to A1 at 10:00 AM"
FINISH_A1 = "End A1 at 10:15 AM"
RESIDENT_A4 = "Resident A4"
SKIP_A1 = "Skip A1 for now"
WORKLIST = "Dr. Lee’s worklist"


class OnSiteMonday(BookedMonday):
    def click(self, label):
        self.act(self.control(label))

    def staff_board(self):
        self.staff()
        self.act(OPEN_DAY)

    def facility_board(self):
        self.calendar()
        self.act(OPEN_DAY)

    def arrive(self, *answers):
        self.act(OPEN_DAY)
        for label in answers:
            self.click(label)
        self.staff_board()
        self.click(LEE_LATE)
        self.assertNotIn(WORKLIST, self.page())
        self.click(LATE_ARRIVAL)


class OnSiteTests(OnSiteMonday, TestCase):
    def test_return_to_the_original_visit_after_seeing_another_resident(self):
        self.arrive(AWAY_A1, READY_A4)
        self.assertNotIn(START_A1, self.page())
        self.click(SKIP_A1)
        self.click(START_A4)
        self.assertNotIn(START_LABEL, self.page())
        self.facility_board()
        self.assertIn("Skipped for now", self.page())
        self.assertIn("In progress", self.page())
        self.assertNotIn("Mark A4", self.page())
        self.click(READY_A1)
        self.staff_board()
        self.assertNotIn("Return to A1", self.page())
        self.click(END_A4)
        self.click(RETURN_A1)
        self.click(FINISH_A1)
        self.assertIn("All visits seen", self.page())
        current = self.day.onsite.session.clinician_view(self.day.clinician.id)
        self.assertEqual([(v.resident, v.status, v.billing_hold) for v in current],
                         [("A1", "seen", True), ("A4", "seen", True)])
        self.facility_board()
        self.assertEqual(self.page().count("<b>Seen</b>"), 2)
        for private in ("billing", "Documentation", WORKLIST, "Mark A", "onsite-"):
            self.assertNotIn(private, self.page())
        self.assert_unchanged()

    def test_unreported_cannot_start_and_stale_action_cannot_cross_roles_or_return(self):
        self.arrive()
        self.assertIn("Waiting for readiness", self.page())
        self.assertNotIn(START_A1, self.page())
        old = self.control(SKIP_A1)
        self.facility_board()
        with self.assertRaises(PermissionError):
            self.act(old)
        self.click(READY_A1)
        self.staff_board()
        with self.assertRaises(PermissionError):
            self.act(old)
        self.click(START_A1)
        end = self.control(END_A1)
        self.act(end)
        with self.assertRaises(PermissionError):
            self.act(end)
        self.assert_unchanged()

    def test_changed_readiness_blocks_contact(self):
        self.arrive(READY_A1)
        start = self.control(START_A1)
        leave = (self.lab.standing.provider, NEXT_DAY)
        self.lab.standing.leave.add(leave)
        self.day.readiness.reconcile()
        self.lab.standing.leave.remove(leave)
        with self.assertRaises(PermissionError):
            self.act(start)
        self.assertNotIn(START_A1, self.page())
        self.assert_unchanged()

    def test_replacement_staff_grant_does_not_inherit_clinician_authority(self):
        self.arrive(READY_A1)
        old = self.control(START_A1)
        grant = self.day.clinician
        self.lab.store.revoke(grant.id)
        self.lab.store.add_login(self.lab.actor, PRACTICE, "staff", grant.subject,
                                 evidence="new-grant", operations=grant.operations)
        self.staff_board()
        self.assertNotIn(WORKLIST, self.page())
        with self.assertRaises(PermissionError):
            self.act(old)

    def test_only_the_assigned_clinician_can_conduct_a_trip(self):
        self.split()
        self.act(OPEN_DAY)
        self.click(READY_A1)
        self.staff_board()
        self.click(KIM_LATE)
        self.click("Dr. Kim arrived at 9:30 AM")
        self.assertNotIn(WORKLIST, self.page())
        self.assertNotIn(START_LABEL, self.page())
        self.assertIsNone(self.day.onsite)

    def test_transfer_retires_start_and_keeps_the_other_visit(self):
        self.arrive(AWAY_A1, READY_A4)
        stale = self.control(START_A4)
        self.lab.simulate_transfer()
        with self.assertRaises(PermissionError):
            self.act(stale)
        self.assertNotIn(RESIDENT_A4, self.page())
        self.assertIn(SKIP_A1, self.page())
        self.assert_unchanged()

    def prepare_return(self):
        self.arrive(AWAY_A1, READY_A4)
        self.click(SKIP_A1)
        self.click(START_A4)
        self.facility_board()
        self.click(READY_A1)

    def test_transfer_of_active_resident_waits_for_end_then_allows_return(self):
        self.prepare_return()
        self.switch("planner")
        self.assertNotIn("Simulate transfer", self.page())
        self.assertIn("Finish the current visit", self.page())
        with self.assertRaises(ValueError):
            self.act("transfer")
        self.staff_board()
        self.click(END_A4)
        self.switch("planner")
        self.click("Simulate transfer")
        self.staff_board()
        self.assertNotIn(RESIDENT_A4, self.page())
        self.click(RETURN_A1)
        self.click(FINISH_A1)
        self.assert_unchanged()

    def test_transfer_of_another_resident_does_not_prevent_ending_contact(self):
        self.arrive(READY_A1)
        self.click(START_A1)
        self.lab.simulate_transfer()
        self.click(END_A1)
        self.assertNotIn(RESIDENT_A4, self.page())
        self.assertIn("<b>Seen</b>", self.page())

    def discharge(self, minutes):
        self.lab.roster.discharge("depart", self.lab.original_period("A", "A1"),
                                  at=NOW + timedelta(days=7, minutes=minutes))

    def test_expired_original_does_not_block_the_next_resident(self):
        self.discharge(105)  # 09:45 exactly, at the delayed start.
        self.arrive(READY_A1, READY_A4)
        self.assertNotIn(START_A1, self.page())
        self.assertIn("Check service and access window", self.page())
        self.click(START_A4)

    def test_entire_return_must_fit_the_same_admission(self):
        for end in (115, 125, 134, 135):
            with self.subTest(minutes_after_8=end):
                self.setUp()
                self.prepare_return()
                self.staff_board()
                self.click(END_A4)
                token = self.control(RETURN_A1)
                self.discharge(end)
                if end == 135:
                    self.act(token)
                    self.click(FINISH_A1)
                else:
                    with self.assertRaises(PermissionError):
                        self.act(token)
                    self.assertNotIn(RETURN_A1, self.page())
                self.assert_unchanged()

    def test_two_bookings_for_one_resident_are_filtered_individually(self):
        row = Occurrence(Need("A1", "followup", 15, NEXT_DAY), "available", "", self.book.remaining[0])
        self.book.confirm(self.lab.actor, (row,), self.lab.original_period("A", "A1").start, "another")
        self.arrive(READY_A1, READY_A4)
        old = self.control("Skip A1 for now · 10:00")
        self.discharge(120)
        with self.assertRaises(PermissionError):
            self.act(old)
        self.assertNotIn(SKIP_A1, self.page())
        self.assertIn(START_A1, self.page())
        self.assertNotIn("Resident A1 · 10:00", self.page())

    def test_last_visit_must_fit_before_return_drive_and_buffer(self):
        self.arrive(READY_A1)
        segment = self.day.onsite.run.segment
        self.day.onsite.available = segment.start + segment.minutes - 10
        self.assertIn("5 min · Review needed", self.page())
        self.assertNotIn(START_LABEL, self.page())
        self.assert_unchanged()
