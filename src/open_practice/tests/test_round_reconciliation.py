from dataclasses import FrozenInstanceError, replace
from datetime import date
from unittest import TestCase

from open_practice.group_scheduling import Segment
from open_practice.round_queue import QueueVisit, Slot
from open_practice.round_reconciliation import Summary, reconcile


WINDOW = Segment(date(2027, 1, 11), "Lee", 60, confirmed=True, start=570)
FIRST = QueueVisit("first", 570, 585, "wrapped", True)
SECOND = QueueVisit("second", 585, 605, "seen", True)
THIRD = QueueVisit("third", 610, 620, "queued", False)
BOOKINGS = (FIRST, SECOND, THIRD)
VISITS = (Slot("first", 575, 587), Slot("second", 594, 618))


class ReconciliationTests(TestCase):
    def test_separate_booked_spent_and_returned_minutes_without_changing_inputs(self):
        result = reconcile(WINDOW, BOOKINGS, VISITS)
        self.assertEqual(result, Summary(booked_minutes=45, contact_minutes=36, returned_minutes=10,
                                         overrun=0, gap_minutes=7))
        self.assertEqual([v.status for v in BOOKINGS], ["wrapped", "seen", "queued"])
        self.assertEqual((WINDOW.minutes, VISITS[1].end), (60, 618))
        with self.assertRaises(FrozenInstanceError):
            result.contact_minutes = 0

    def test_return_after_seeing_next_resident_counts_only_actual_gap_and_late_finish(self):
        # Second contact on the schedule happens first. The clinician then returns to the first resident.
        contacts = (Slot("second", 585, 610), Slot("first", 615, 640))
        self.assertEqual(reconcile(WINDOW, BOOKINGS, contacts), Summary(45, 50, 10, 10, 5))

    def test_gap_minutes_exclude_unused_edges_and_include_every_internal_gap(self):
        third = replace(THIRD, status="seen")
        contacts = (Slot("first", 575, 580), Slot("second", 590, 600), Slot("third", 612, 615))
        result = reconcile(WINDOW, (FIRST, SECOND, third), contacts)
        self.assertEqual(result, Summary(45, 18, 0, 0, 22))

    def test_adjacent_contacts_and_exact_end_need_no_extra_minutes(self):
        contacts = (Slot("first", 570, 585), Slot("second", 585, 630))
        self.assertEqual(reconcile(WINDOW, BOOKINGS, contacts), Summary(45, 60, 10, 0, 0))

    def test_no_contacts_when_every_visit_is_returned(self):
        queued = tuple(replace(v, status="queued") for v in BOOKINGS)
        self.assertEqual(reconcile(WINDOW, queued, ()), Summary(45, 0, 45, 0, 0))

    def test_single_historical_contact_can_overrun_with_no_gap(self):
        original = replace(FIRST, ready=False, valid_until=585)
        self.assertEqual(reconcile(WINDOW, (original,), (Slot("first", 630, 645),)),
                         Summary(15, 15, 0, 15, 0))

    def test_midnight_boundaries_and_zero_start(self):
        segment = replace(WINDOW, start=0, minutes=1440)
        first = replace(FIRST, start=0, end=15)
        self.assertEqual(reconcile(segment, (first, SECOND), (Slot("first", 0, 10), Slot("second", 1420, 1440))),
                         Summary(35, 30, 0, 0, 1410))

    def test_missing_duplicate_unknown_and_queued_contacts_are_rejected(self):
        a, b = VISITS
        for contacts in ((), (a,), (b,), (a, replace(b, reference="first")),
                         (a, replace(b, reference="unknown")), (a, b, Slot("third", 618, 620))):
            with self.subTest(contacts=contacts), self.assertRaises(ValueError):
                reconcile(WINDOW, BOOKINGS, contacts)

    def test_reject_early_overlapping_out_of_order_and_malformed_contacts(self):
        a, b = VISITS
        cases = (None, list(VISITS), (FIRST, b), (a, replace(b, start=586)), VISITS[::-1],
                 (replace(a, start=569), b), (Slot("second", 570, 580), Slot("first", 580, 590)),
                 (replace(a, reference=" first"), b), (replace(a, reference=[]), b),
                 (replace(a, end=a.start), b), (replace(a, start=False), b),
                 (a, replace(b, end=618.0)), (a, replace(b, end=1441)))
        for contacts in cases:
            with self.subTest(contacts=contacts), self.assertRaises(ValueError):
                reconcile(WINDOW, BOOKINGS, contacts)

    def test_reject_unfinished_statuses_and_invalid_original_booking_snapshots(self):
        for status in ("waiting", "skipped", "in_contact"):
            unfinished = replace(THIRD, status=status)
            with self.subTest(status=status), self.assertRaises(ValueError):
                reconcile(WINDOW, (FIRST, SECOND, unfinished), VISITS)
        cases = ((), None, list(BOOKINGS), (FIRST, SECOND, None), (SECOND, FIRST, THIRD),
                 (FIRST, SECOND, replace(THIRD, reference="first")),
                 (FIRST, SECOND, replace(THIRD, start=600)), (FIRST, SECOND, replace(THIRD, end=631)),
                 (replace(FIRST, start=569), SECOND, THIRD))
        for bookings in cases:
            with self.subTest(bookings=bookings), self.assertRaises(ValueError):
                reconcile(WINDOW, bookings, VISITS)
        for segment in (None, replace(WINDOW, confirmed=False), replace(WINDOW, minutes=0)):
            with self.subTest(segment=segment), self.assertRaises(ValueError):
                reconcile(segment, BOOKINGS, VISITS)
