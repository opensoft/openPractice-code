from dataclasses import asdict, replace
from datetime import date, datetime, timedelta
from unittest import TestCase

from open_practice.rounds_simulator import Block
from open_practice.rounds_travel import Capacity, Drive, capacity


MONDAY = date(2027, 1, 4)


class TravelCapacityTests(TestCase):
    def setUp(self):
        self.block = Block("doctor", 120, "home", "office", frozenset({"A"}), buffer=15)
        self.outward = Drive("home", "A", MONDAY, 540, 600, 10)
        self.early = Drive("A", "office", MONDAY, 555, 600, 20)
        self.late = Drive("A", "office", MONDAY, 600, 720, 30)
        self.drives = (self.outward, self.early, self.late)

    def compare(self, **changes):
        args = dict(block=self.block, site="A", day=MONDAY, start=540, setup=5,
                    estimates=self.drives, home_allowed=True)
        return capacity(**{**args, **changes})

    def test_return_traffic_reserves_capacity_and_protects_buffer(self):
        result = self.compare()
        self.assertEqual(result, Capacity(555, 60, 10, 30, 645, False))
        self.assertEqual(result.return_at + self.block.buffer, 660)
        self.assertEqual(result, self.compare(estimates=reversed(self.drives)))

    def test_earlier_finish_requires_the_larger_early_allowance(self):
        early = replace(self.early, minutes=40)
        late = replace(self.late, minutes=10)
        result = self.compare(estimates=[self.outward, early, late])
        self.assertEqual((result.minutes, result.inbound, result.return_at), (50, 40, 645))
        for minute in range(result.start, result.start + result.minutes + 1):
            duration = early.minutes if minute < 600 else late.minutes
            self.assertLessEqual(minute + duration, result.return_at)

    def test_outbound_and_return_must_be_dated_and_directed(self):
        wrong = replace(self.outward, origin="A", destination="home")
        tomorrow = MONDAY + timedelta(days=1)
        self.assertIsNone(self.compare(estimates=[wrong, self.early, self.late]))
        self.assertIsNone(self.compare(day=tomorrow))
        self.assertIsNone(self.compare(estimates=[self.outward, self.late]))
        self.assertIsNone(self.compare(estimates=[]))
        self.assertIsNone(self.compare(start=600))

    def test_gap_truncates_last_departure_without_skipping_a_minute(self):
        delayed = replace(self.late, start=601)
        result = self.compare(estimates=(self.outward, self.early, delayed))
        self.assertEqual(result.start + result.minutes, 599)
        self.assertEqual(result.return_at, 619)
        bridge = Drive("A", "office", MONDAY, 600, 601, 25, fallback=True)
        bridged = self.compare(estimates=(self.outward, self.early, delayed, bridge))
        self.assertEqual(bridged, Capacity(555, 60, 10, 30, 645, True))

    def test_fallback_is_flagged_only_when_used(self):
        spare = replace(self.early, end=720, minutes=55, fallback=True)
        self.assertEqual(self.compare(estimates=(*self.drives, spare)), self.compare())
        result = self.compare(estimates=(self.outward, spare))
        self.assertEqual(result, Capacity(555, 35, 10, 55, 645, True))
        outbound = replace(self.outward, fallback=True)
        self.assertTrue(self.compare(estimates=(outbound, self.early, self.late)).fallback)
        stale = replace(spare, day=MONDAY - timedelta(days=7))
        self.assertIsNone(self.compare(estimates=(self.outward, stale)))

    def test_longest_equal_priority_allowance_wins(self):
        outbound = replace(self.outward, minutes=20)
        inbound = replace(self.early, end=720, minutes=35)
        drives = (*self.drives, outbound, inbound)
        self.assertEqual(self.compare(estimates=drives), Capacity(565, 45, 20, 35, 645, False))
        self.assertEqual(self.compare(estimates=drives), self.compare(estimates=reversed(drives)))

    def test_reverse_itinerary_uses_separate_travel_and_requires_permission(self):
        block = replace(self.block, start="office", end="home")
        drives = (Drive("office", "A", MONDAY, 720, 900, 25),
                  Drive("A", "home", MONDAY, 720, 900, 15))
        result = self.compare(block=block, start=780, estimates=drives)
        self.assertEqual(result, Capacity(810, 60, 25, 15, 885, False))
        self.assertIsNone(self.compare(block=block, start=780, estimates=drives, home_allowed=False))
        self.assertIsNone(self.compare(home_allowed=False))
        self.assertIsNone(self.compare(home_allowed=1))
        self.assertIsNone(self.compare(site="B"))

    def test_colocated_endpoints_need_no_estimates(self):
        block = replace(self.block, start="A", end="A")
        result = self.compare(block=block, estimates=[], home_allowed=False)
        self.assertEqual(result, Capacity(545, 100, 0, 0, 645, False))

    def test_endpoints_are_absent_from_display_and_result_data(self):
        result = self.compare()
        for endpoint in ("home", "office"):
            self.assertNotIn(endpoint, repr(self.drives))
            self.assertNotIn(endpoint, repr(result))
            self.assertNotIn(endpoint, repr(asdict(result)))

    def test_no_usable_verified_time_returns_none(self):
        long_return = replace(self.early, minutes=90)
        self.assertIsNone(self.compare(estimates=[self.outward, long_return]))
        self.assertIsNone(self.compare(setup=95))
        self.assertIsNone(self.compare(start=1390))
        self.assertIsNone(self.compare(setup=-1))
        self.assertIsNone(self.compare(day=datetime(2027, 1, 4)))

    def test_bad_estimate_is_rejected(self):
        for change in ({"origin": " "}, {"start": -1}, {"end": 1441}, {"end": 540},
                       {"day": None}, {"minutes": True}, {"minutes": -1}, {"fallback": 1}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                replace(self.outward, **change)
