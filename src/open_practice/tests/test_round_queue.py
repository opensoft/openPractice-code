from dataclasses import FrozenInstanceError, replace
from datetime import date
from unittest import TestCase

from open_practice.group_scheduling import Segment
from open_practice.round_queue import Plan, QueueVisit, Slot, preview
from open_practice.rounds_session import RoundsSession, Visit


MONDAY = date(2027, 1, 11)
WINDOW = Segment(MONDAY, "Lee", 30, start=570, confirmed=True)
FIRST = QueueVisit("first", 570, 585, "waiting", True)
SECOND = QueueVisit("second", 585, 600, "waiting", True)


class RoundQueueTests(TestCase):
    def test_return_to_skipped_resident_after_seeing_next_visit(self):
        session = RoundsSession(
            "practice", "A", (Visit("first", "A1", ready=False), Visit("second", "A4")),
            authorize=lambda *args: True,
        )

        def snapshot():
            return tuple(replace(slot, status=visit.status, ready=visit.ready)
                         for slot, visit in zip((FIRST, SECOND), session.clinician_view("Lee"), strict=True))

        session.skip("Lee", "first")
        self.assertEqual(preview(WINDOW, snapshot(), available=570),
                         Plan((Slot("second", 585, 600),), ("first",), 0))
        session.start("Lee", "second")
        session.set_ready("coordinator", "first", True)
        during_contact = snapshot()
        with self.assertRaisesRegex(ValueError, "between contacts"):
            preview(WINDOW, during_contact, available=590)
        session.end("Lee", "second")
        before = snapshot()
        self.assertEqual(preview(WINDOW, before, available=600),
                         Plan((Slot("first", 600, 615),), (), 15))
        self.assertEqual(snapshot(), before)

    def test_early_availability_and_booked_gaps_preserve_original_times(self):
        window = replace(WINDOW, minutes=55)
        last = QueueVisit("third", 610, 625, "waiting", True)
        visits = (replace(FIRST, status="skipped"), SECOND, last)
        self.assertEqual(preview(window, visits, available=550).slots,
                         (Slot("first", 570, 585), Slot("second", 585, 600), Slot("third", 610, 625)))
        self.assertEqual(preview(window, visits, available=580),
                         Plan((Slot("first", 580, 595), Slot("second", 595, 610),
                               Slot("third", 610, 625)), (), 0))

    def test_service_limit_applies_to_the_full_delayed_visit(self):
        tight = replace(FIRST, valid_until=599)
        exact = replace(SECOND, valid_until=600)
        self.assertEqual(preview(WINDOW, (tight, exact), available=585),
                         Plan((Slot("second", 585, 600),), (), 0, ("first",)))
        for limit in (-1, False, 599.5, 1441):
            with self.subTest(limit=limit), self.assertRaises(ValueError):
                replace(FIRST, valid_until=limit)

    def test_not_ready_visits_wait_without_reserving_time(self):
        visits = (replace(FIRST, ready=False), replace(SECOND, status="skipped", ready=False))
        self.assertEqual(preview(WINDOW, visits, available=610), Plan((), ("first", "second"), 0))
        self.assertEqual(preview(WINDOW, (visits[0], SECOND), available=590),
                         Plan((Slot("second", 590, 605),), ("first",), 5))

    def test_completed_and_returned_visits_never_reenter_the_queue(self):
        for status in ("seen", "wrapped", "queued"):
            with self.subTest(status=status):
                visits = (replace(FIRST, status=status), replace(SECOND, status=status, ready=False))
                self.assertEqual(preview(WINDOW, visits, available=615), Plan((), (), 0))

    def test_delay_retains_full_durations_and_does_not_wrap_at_midnight(self):
        window = replace(WINDOW, start=1410)
        visits = (replace(FIRST, start=1410, end=1430), replace(SECOND, start=1430, end=1440))
        result = preview(window, visits, available=1440)
        self.assertEqual(result, Plan((Slot("first", 1440, 1460), Slot("second", 1460, 1470)), (), 30))
        for instance, field in ((result, "overrun"), (result.slots[0], "start"), (visits[0], "start")):
            with self.assertRaises(FrozenInstanceError):
                setattr(instance, field, 0)

    def test_reject_bad_references_status_flags_and_times(self):
        for changes in ({"reference": ""}, {"reference": " a"}, {"status": "done"}, {"status": None},
                        {"ready": 1}, {"ready": None}, {"start": True}, {"end": 580.0},
                        {"start": -1}, {"end": 1441}, {"end": 570}, {"start": 590}):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                replace(FIRST, **changes)

    def test_validate_the_full_booking_even_when_visits_would_be_omitted(self):
        cases = ((), None, [FIRST], (None,), (SECOND, FIRST), (FIRST, replace(SECOND, reference="first")),
                 (replace(FIRST, start=569, status="wrapped"),), (replace(SECOND, end=601, ready=False),),
                 (FIRST, replace(SECOND, start=584, status="seen")))
        for visits in cases:
            with self.subTest(visits=visits), self.assertRaises(ValueError):
                preview(WINDOW, visits, available=570)

    def test_reject_unconfirmed_windows_and_invalid_availability(self):
        for segment in (None, replace(WINDOW, confirmed=False), replace(WINDOW, minutes=0)):
            with self.subTest(segment=segment), self.assertRaises(ValueError):
                preview(segment, (FIRST,), available=570)
        for minute in (-1, 1441, False, None, 585.0):
            with self.subTest(minute=minute), self.assertRaises(ValueError):
                preview(WINDOW, (FIRST,), available=minute)
