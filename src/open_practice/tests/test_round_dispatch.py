"""Synthetic dispatch reports for recurring rounds and substitute clinicians."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import FrozenInstanceError, replace
from datetime import date, timedelta
from threading import Barrier
from unittest import TestCase

from open_practice.group_scheduling import Segment
from open_practice.round_dispatch import RoundDispatch


WINDOW = Segment(date(2027, 1, 4), "doc", 60, confirmed=True, start=540)
SUBSTITUTE = replace(WINDOW, provider="substitute", mode="flexible")


class RoundDispatchTests(TestCase):
    def setUp(self):
        self.allowed = {"early", "late"}
        self.windows = {WINDOW, SUBSTITUTE}
        self.dispatch = RoundDispatch("practice", "A", authorize=self.authorize)

    def authorize(self, actor, practice, site, segment):
        return ((practice, site) == ("practice", "A")
                and actor in self.allowed and segment in self.windows)

    def test_late_reports_retain_actual_staff_and_times_without_moving_calendar(self):
        self.assertIsNone(self.dispatch.get(WINDOW))
        departed = self.dispatch.depart("early", WINDOW, 610)
        self.assertEqual((departed.departed, departed.departed_by), (610, "early"))
        self.assertEqual((departed.arrived, departed.arrived_by), (None, None))
        arrived = self.dispatch.arrive("late", WINDOW, 635)
        self.assertEqual(arrived, replace(departed, arrived=635, arrived_by="late"))
        self.assertEqual(self.dispatch.get(WINDOW), arrived)
        self.assertEqual((arrived.segment.start, arrived.segment.minutes), (540, 60))
        self.assertIsNone(departed.arrived)
        with self.assertRaises(FrozenInstanceError):
            arrived.arrived = 599

    def test_only_identical_staff_and_time_can_replay_each_report(self):
        departed = self.dispatch.depart("early", WINDOW, 510)
        self.assertEqual(self.dispatch.depart("early", WINDOW, 510), departed)
        arrived = self.dispatch.arrive("late", WINDOW, 535)
        self.assertEqual(self.dispatch.depart("early", WINDOW, 510), arrived)
        self.assertEqual(self.dispatch.arrive("late", WINDOW, 535), arrived)
        for action, actor, minute in (
            (self.dispatch.depart, "early", 511), (self.dispatch.depart, "late", 510),
            (self.dispatch.arrive, "late", 536), (self.dispatch.arrive, "early", 535),
        ):
            with self.assertRaises(ValueError):
                action(actor, WINDOW, minute)
        self.assertEqual(self.dispatch.get(WINDOW), arrived)

    def test_reject_invalid_actor_capacity_minutes_and_event_order(self):
        with self.assertRaises(ValueError):
            self.dispatch.depart(" ", WINDOW, 500)
        for invalid in (None, replace(WINDOW, confirmed=False), replace(WINDOW, minutes=0)):
            with self.assertRaises(ValueError):
                self.dispatch.depart("early", invalid, 500)
        for invalid in (True, 5.0, -1, 1440, None):
            with self.assertRaises(ValueError):
                self.dispatch.depart("early", WINDOW, invalid)
        with self.assertRaises(ValueError):
            self.dispatch.arrive("early", WINDOW, 540)
        before = self.dispatch.depart("early", WINDOW, 510)
        for invalid in (509, 510, 1440):
            with self.assertRaises(ValueError):
                self.dispatch.arrive("early", WINDOW, invalid)
        self.assertEqual(self.dispatch.get(WINDOW), before)

    def test_independent_dates_and_substitutes_can_report_same_minutes(self):
        next_day = replace(WINDOW, day=WINDOW.day + timedelta(days=1))
        self.windows.add(next_day)
        for segment in (WINDOW, SUBSTITUTE, next_day):
            self.dispatch.depart("early", segment, 0)
        for segment in (WINDOW, SUBSTITUTE, next_day):
            trip = self.dispatch.arrive("late", segment, 1439)
            self.assertEqual((trip.segment, trip.departed, trip.arrived), (segment, 0, 1439))

    def test_changed_or_competing_window_cannot_reuse_trip(self):
        original = self.dispatch.depart("early", WINDOW, 510)
        for changed in (replace(WINDOW, start=541), replace(WINDOW, minutes=30),
                        replace(WINDOW, mode="flexible"), replace(WINDOW, start=700)):
            self.windows.add(changed)
            self.assertIsNone(self.dispatch.get(changed))
            with self.assertRaises(ValueError):
                self.dispatch.depart("early", changed, 510)
            with self.assertRaises(ValueError):
                self.dispatch.arrive("early", changed, 535)
        self.assertEqual(self.dispatch.get(WINDOW), original)

    def test_recheck_practice_site_assignment_and_grant_including_retry(self):
        for scope in (("practice", "B"), ("other", "A")):
            other = RoundDispatch(*scope, authorize=self.authorize)
            with self.assertRaises(PermissionError):
                other.depart("early", WINDOW, 510)
        original = self.dispatch.depart("early", WINDOW, 510)
        self.windows.remove(WINDOW)
        with self.assertRaises(PermissionError):
            self.dispatch.arrive("early", WINDOW, 535)
        self.assertEqual(self.dispatch.get(WINDOW), original)
        self.windows.add(WINDOW)
        arrived = self.dispatch.arrive("early", WINDOW, 535)
        self.allowed.remove("early")
        with self.assertRaises(PermissionError):
            self.dispatch.depart("early", WINDOW, 510)
        with self.assertRaises(PermissionError):
            self.dispatch.arrive("early", WINDOW, 535)
        self.assertEqual(self.dispatch.get(WINDOW), arrived)

    def test_late_revocation_cannot_create_or_complete_a_trip(self):
        reads = iter((True, 1, True, True, True, False))
        tracker = RoundDispatch("practice", "A", authorize=lambda *args: next(reads))
        with self.assertRaises(PermissionError):
            tracker.depart("early", WINDOW, 510)
        self.assertIsNone(tracker.get(WINDOW))
        departed = tracker.depart("early", WINDOW, 510)
        with self.assertRaises(PermissionError):
            tracker.arrive("early", WINDOW, 535)
        self.assertEqual(tracker.get(WINDOW), departed)

    def race(self, operation, values):
        barrier = Barrier(2)

        def attempt(value):
            barrier.wait(timeout=5)
            try:
                return operation(value)
            except ValueError:
                return None

        with ThreadPoolExecutor(max_workers=2) as pool:
            return [trip for trip in pool.map(attempt, values) if trip is not None]

    def test_simultaneous_competing_departures_and_arrivals_have_one_winner(self):
        overlap = replace(WINDOW, start=555)
        self.windows.add(overlap)
        depart = self.dispatch.depart
        winner, = self.race(lambda segment: depart("early", segment, 510), (WINDOW, overlap))
        left, right = self.race(lambda actor: depart(actor, winner.segment, 510), ("early", "early"))
        self.assertEqual((left, right), (winner, winner))
        arrived, = self.race(lambda minute: self.dispatch.arrive("late", winner.segment, minute), (535, 536))
        self.assertEqual(self.dispatch.get(winner.segment), arrived)
        self.assertIn(arrived.arrived, (535, 536))
