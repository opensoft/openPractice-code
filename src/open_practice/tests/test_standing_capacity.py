from dataclasses import FrozenInstanceError, asdict, replace
from datetime import date, timedelta
from unittest import TestCase

from open_practice.group_scheduling import Segment
from open_practice.relief_coverage import Candidate
from open_practice.rounds_eligibility import Credential
from open_practice.rounds_simulator import Block
from open_practice.rounds_travel import Capacity, Drive
from open_practice.standing_capacity import Window, plan


ON_DEMAND = "on-demand"
MONDAY = date(2027, 1, 4)
WEDNESDAY = MONDAY + timedelta(days=2)
FRIDAY = MONDAY + timedelta(days=4)


class StandingCapacityTests(TestCase):
    def setUp(self):
        block = Block("Lee", 180, "home", "office", frozenset({"A"}), buffer=10)
        candidate = Candidate(block, 480, True, home_allowed=True)
        self.monday = Window(MONDAY, "fixed", candidate)
        short = replace(candidate, block=replace(block, minutes=120))
        self.wednesday = Window(WEDNESDAY, "flexible", short)
        self.friday = Window(FRIDAY, ON_DEMAND, replace(short, confirmed=False))
        self.credential = Credential("P", "A", "rounds", "Lee", MONDAY)
        self.drives = tuple(
            drive for day, outbound in ((MONDAY, 15), (WEDNESDAY, 20), (FRIDAY, 10))
            for drive in (Drive("home", "A", day, 480, 510, outbound),
                          Drive("A", "office", day, 490, 660, 30))
        )

    def preview(self, **changes):
        args = dict(practice="P", site="A", service="rounds",
                    windows=(self.monday, self.wednesday, self.friday),
                    credentials=(self.credential,), estimates=self.drives)
        return plan(**{**args, **changes})

    def test_net_patient_time_by_date_without_requests(self):
        rows = self.preview(windows=iter((self.friday, self.wednesday, self.monday)),
                            credentials=iter((self.credential,)), estimates=iter(self.drives))
        self.assertIsInstance(rows, tuple)
        monday, wednesday, friday = rows
        self.assertEqual(monday.segment, Segment(MONDAY, "Lee", 120, "fixed", True, 500))
        self.assertEqual(monday.travel, Capacity(500, 120, 15, 30, 650, False))
        self.assertEqual(wednesday.segment, Segment(WEDNESDAY, "Lee", 55, "flexible", True, 505))
        self.assertEqual(wednesday.travel, Capacity(505, 55, 20, 30, 590, False))
        self.assertEqual((monday.reason, wednesday.reason), ("", ""))
        self.assertEqual((friday.day, friday.mode, friday.provider), (FRIDAY, ON_DEMAND, "Lee"))
        self.assertIn("unconfirmed", friday.reason)
        self.assertIsNone(friday.segment)
        self.assertIsNone(friday.travel)
        for endpoint in ("home", "office"):
            self.assertNotIn(endpoint, repr([asdict(row) for row in rows]))
        with self.assertRaises(FrozenInstanceError):
            monday.reason = "changed"

    def test_confirmed_friday_uses_its_own_provider_and_setup(self):
        block = replace(self.friday.candidate.block, provider="Kim")
        friday = replace(self.friday, candidate=replace(self.friday.candidate, block=block, confirmed=True))
        kim = replace(self.credential, provider="Kim", start=FRIDAY)
        friday_row, = self.preview(windows=(friday,), credentials=(kim,), setup=10)
        self.assertEqual(friday_row.segment, Segment(FRIDAY, "Kim", 60, ON_DEMAND, True, 500))
        self.assertEqual(friday_row.reason, "")

    def test_later_leave_and_expiry_do_not_remove_earlier_capacity(self):
        monday, wednesday, friday = self.preview(
            leave=iter((("Lee", WEDNESDAY), ("Kim", MONDAY))),
            credentials=(replace(self.credential, expires=FRIDAY),))
        self.assertTrue(monday.segment.confirmed)
        self.assertIn("leave", wednesday.reason)
        self.assertIn("credential", friday.reason)
        for unavailable in (wednesday, friday):
            self.assertIsNone(unavailable.segment)
            self.assertIsNone(unavailable.travel)

    def test_missing_return_leg_and_private_departure_require_evidence(self):
        blocked = replace(self.monday, candidate=replace(self.monday.candidate, home_allowed=False))
        monday, wednesday = self.preview(windows=(blocked, self.wednesday),
                                         estimates=self.drives[:3])
        self.assertIn("permission", monday.reason)
        self.assertIn("travel", wednesday.reason)
        for unavailable in (monday, wednesday):
            self.assertIsNone(unavailable.segment)
            self.assertIsNone(unavailable.travel)

    def test_duplicate_dates_are_rejected_across_modes(self):
        duplicate = replace(self.friday, day=MONDAY)
        with self.assertRaisesRegex(ValueError, "one window per date"):
            self.preview(windows=(self.monday, duplicate))

    def test_empty_plan_and_invalid_inputs(self):
        self.assertEqual(self.preview(windows=()), ())
        for change in ({"day": "Monday"}, {"mode": "pending"}, {"candidate": None}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                replace(self.monday, **change)
        for change in ({"practice": ""}, {"setup": -1}, {"setup": False}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                self.preview(windows=(), **change)
