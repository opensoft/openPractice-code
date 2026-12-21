from dataclasses import replace
from tempfile import TemporaryDirectory
from unittest import TestCase

from open_practice.rounds_eligibility import Equipment
from practice import PRACTICE, Practice
from rounds import Planner, WEEK, request
from staffing import KIT, SECOND, WEDNESDAY, compare, staffing_lines


class SharedEquipmentTests(TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        practice = Practice(folder.name)
        request(practice, practice.login("maya"), "N2", ["N2-2", "N2-3", "N2-4"])
        self.planner = Planner(practice, practice.login("maya"))
        for i in range(3):
            self.planner.closeout("N2", i, include_return=True)
        self.data = self.planner.snapshot()
        self.kit = Equipment(PRACTICE, "N2", WEDNESDAY, KIT, 570, 630)

    def test_one_kit_cannot_cover_two_simultaneous_visits(self):
        unrestricted = compare(self.data, "N2")[1]
        self.assertEqual(len(unrestricted.assignments), 4)
        one, pair = compare(self.data, "N2", shared_windows=iter([self.kit]))
        self.assertEqual(len(one.assignments), 2)
        self.assertEqual(len(pair.assignments), 2)
        first, second = sorted(pair.assignments, key=lambda a: a.start)
        self.assertGreaterEqual(first.start, 570)
        self.assertLessEqual(first.end, second.start)
        self.assertLessEqual(second.end, 660 - 18 - 15)
        self.assertEqual(len(pair.pending), 2)
        self.assertIn("up to two clinicians fit 2 of 4.", " ".join(staffing_lines(self.planner, self.data)))
        self.assertEqual(self.planner.snapshot(), self.data)
        self.assertFalse(self.planner.history())

    def test_missing_or_out_of_scope_kit_is_not_available(self):
        for windows in ((), (replace(self.kit, confirmed=False),), (replace(self.kit, practice="other"),),
                        (replace(self.kit, site="N1"),), (replace(self.kit, day=WEEK),),
                        (replace(self.kit, resource="other"),), (replace(self.kit, end=591),)):
            with self.subTest(windows=windows):
                for plan in compare(self.data, "N2", shared_windows=windows):
                    self.assertFalse(plan.assignments)
                    self.assertEqual(len(plan.pending), 4)

    def test_noncontiguous_windows_and_leave_are_both_observed(self):
        windows = (replace(self.kit, end=592), replace(self.kit, start=606))
        pair = compare(self.data, "N2", leave=((SECOND, WEDNESDAY),), shared_windows=windows)[1]
        self.assertEqual(len(pair.assignments), 1)
        self.assertNotIn(SECOND, pair.capacity)
        self.assertEqual(pair.assignments[0].end, 592)
