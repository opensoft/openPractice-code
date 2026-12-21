from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from open_practice.rebalance import RebalanceReview, WeekInputs
from open_practice.reviewed_timings import ReviewedTimings
from open_practice.rounds_simulator import Block, Visit
from open_practice.timing_history import Observation


MONDAY = date(2027, 1, 4)
START = datetime(2026, 11, 2, 9, tzinfo=timezone.utc)
CONTACT = ("contact", "resident", "follow-up")
DRIVE = ("travel", "office", "north", "morning")
SETUP = ("setup", "north")


class ReviewedTimingTests(TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "history.sqlite"
        self.allowed = {("planner", "practice")}
        self.store = self.open_store()
        block = Block("provider", 180, "office", "office", frozenset(("north", "south")))
        self.inputs = WeekInputs(block, block, (Visit("v1", "north", 20), Visit("v2", "south", 30)),
                                 {(a, b): 15 for a in ("north", "office", "south")
                                  for b in ("north", "office", "south") if a != b},
                                 {"north": 5, "south": 5}, (("north",), ("south",)), revision=1)

    def open_store(self):
        return ReviewedTimings(self.path, "practice", authorize=lambda a, p, operation: (a, p) in self.allowed)

    def sample(self, i, key=CONTACT, minutes=26):
        start = START + timedelta(days=i)
        return Observation(str(i), key, start, start + timedelta(minutes=minutes),
                           approved=True, provider="provider")

    def read(self, practice="practice", week=MONDAY):
        return self.store.week("planner", practice, week, self.inputs,
                               contacts={"v1": CONTACT}, period="morning")

    def test_restart_and_directional_routes_contact_and_setup(self):
        for i, (key, minutes) in enumerate([(CONTACT, 26), (DRIVE, 10), (SETUP, 9)]):
            for j in range(3):
                self.store.record("planner", self.sample(i * 3 + j, key, minutes))
        self.store = self.open_store()
        current = self.read()
        self.assertEqual(current.visits[0].minutes, 26)
        self.assertEqual(current.visits[1].minutes, 30)
        self.assertEqual(current.travel["office", "north"], 10)
        self.assertEqual(current.travel["north", "office"], 15)
        self.assertEqual(current.overhead["north"], 9)
        self.assertEqual(self.inputs.visits[0].minutes, 20)

    def test_duplicate_and_conflicting_observations(self):
        sample = self.sample(1)
        with ThreadPoolExecutor(2) as pool:
            list(pool.map(lambda _: self.store.record("planner", sample), range(2)))
        version = self.read().revision
        with self.assertRaises(ValueError):
            self.store.record("planner", self.sample(1, minutes=42))
        self.assertEqual(self.read().revision, version)
        self.store.record("planner", self.sample(2))
        self.assertEqual(self.read().visits[0].minutes, 20)

    def test_shorter_contact_does_not_cut_required_time_or_fill_unknowns(self):
        for i in range(3):
            self.store.record("planner", self.sample(i, minutes=12))
        self.assertEqual(self.read().visits[0].minutes, 20)
        self.inputs = replace(self.inputs, visits=(Visit("v1", "north", None), self.inputs.visits[1]))
        self.assertIsNone(self.read().visits[0].minutes)

    def test_observation_crossing_week_start_can_invalidate_an_earlier_contact(self):
        self.store.record("planner", self.sample(0))
        self.store.record("planner", self.sample(1))
        sunday = datetime(2027, 1, 3, 23, 20, tzinfo=timezone.utc)
        self.store.record("planner", Observation("prior", CONTACT, sunday, sunday + timedelta(minutes=26),
                                                 approved=True, provider="provider"))
        self.store.record("planner", Observation("spanning", DRIVE, sunday + timedelta(minutes=20),
                                                 sunday + timedelta(minutes=46), approved=True, provider="provider"))
        self.assertEqual(self.read().visits[0].minutes, 20)

    def test_recorder_cannot_approve_or_read_other_practices(self):
        recorder = ReviewedTimings(self.path, "other", authorize=lambda a, p, op: op == "record")
        with self.assertRaises(PermissionError):
            recorder.record("recorder", self.sample(0))
        recorder.record("recorder", replace(self.sample(0), approved=False))
        self.assertEqual(self.read().revision, self.inputs.revision)

    def test_authority_and_practice_are_rechecked(self):
        with self.assertRaises(PermissionError):
            self.read("other")
        self.allowed.clear()
        with self.assertRaises(PermissionError):
            self.read()
        with self.assertRaises(PermissionError):
            self.store.record("planner", self.sample(0))

    def test_new_history_invalidates_review_even_before_learning_threshold(self):
        board = RebalanceReview("practice", authorize=lambda a, p: (a, p) in self.allowed, read=self.read)
        first = board.propose("planner", MONDAY, trigger="weekly")
        self.assertEqual(board.propose("planner", MONDAY), first)
        self.store.record("planner", self.sample(0))
        self.assertEqual(board.review("planner", first.id, "approve").status, "stale")
        self.assertGreater(board.propose("planner", MONDAY).revision, first.revision)
