from dataclasses import replace
from tempfile import TemporaryDirectory
from unittest import TestCase

from practice import Practice, select_role
from rounds import Planner, request
from staffing import SECOND, WEDNESDAY, compare, staffing_lines


class StaffingTests(TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.practice = Practice(folder.name)
        request(self.practice, self.practice.login("maya"), "N2", ["N2-2", "N2-3", "N2-4"])
        self.session = self.practice.login("maya")
        self.planner = Planner(self.practice, self.session)

    def test_learning_changes_the_team_size_within_wednesday(self):
        initial = self.planner.snapshot()
        self.assertEqual(len(compare(initial, "N2")[0].assignments), 4)
        for i in range(3):
            self.planner.closeout("N2", i, include_return=True)
        data = self.planner.snapshot()
        one, pair = compare(data, "N2")
        self.assertEqual((pair.rostered, pair.eligible, pair.available), (3, 2, 2))
        self.assertEqual((len(one.assignments), len(pair.assignments), pair.headcount), (3, 4, 2))
        self.assertEqual(len({a.id for a in pair.assignments}), 4)
        self.assertEqual(pair.capacity[SECOND], 120 - 12 - 8 - 18 - 15)
        for assignment in pair.assignments:
            self.assertGreaterEqual(assignment.start, 540 + 12 + 8)
            self.assertLessEqual(assignment.end, 660 - 18 - 15)
        self.assertIn("One clinician fits 3 of 4. Up to two fit 4 of 4.", " ".join(staffing_lines(self.planner, data)))
        self.assertEqual(self.planner.snapshot(), data)
        self.assertFalse(self.planner.history())

    def test_missing_drive_leave_expiry_and_unconfirmed_capacity(self):
        data = self.planner.snapshot()
        travel = dict(data.travel)
        del travel["N2", "office"]
        self.assertIsNone(compare(replace(data, travel=travel), "N2"))
        monday = compare(data, "N1")[1]
        self.assertEqual((monday.eligible, monday.available), (3, 2))
        wednesday = compare(data, "N2", leave=((SECOND, WEDNESDAY),))[1]
        self.assertEqual((wednesday.eligible, wednesday.available), (2, 1))
        self.assertNotIn(SECOND, wednesday.capacity)
        on_leave = iter(((SECOND, WEDNESDAY),))
        self.assertEqual(compare(data, "N2", leave=on_leave)[1], wednesday)
        self.assertEqual(compare(data, "S2")[1].eligible, 1)

    def test_staff_selection_required_for_delivery(self):
        data = self.planner.snapshot()
        select_role(self.session, "facility", "N2")
        with self.assertRaises(PermissionError):
            staffing_lines(self.planner, data)
