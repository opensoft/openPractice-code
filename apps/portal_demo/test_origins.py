from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from origins import _compare, alternatives
from practice import Practice, select_role
from rounds import Planner, signature


class OriginTests(TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.practice = Practice(folder.name)
        self.session = self.practice.login("maya")
        self.planner = Planner(self.practice, self.session)
        self.week = self.planner.snapshot()
        self.result = self.week.compare()

    def test_compare_independent_ends_without_changing_the_saved_proposal(self):
        self.planner.compare(signature(self.week))
        original = tuple(self.planner.history()[0])
        north, south = alternatives(self.planner, self.week, self.result)
        self.assertIn("Suggested · Start from Provider home · Finish at Provider home", north[1][0])
        self.assertIn("18 min driving", north[1][0])
        self.assertIn("Suggested · Start from Practice office · Finish at Practice office", south[1][0])
        self.assertTrue(any("Start from Provider home · Finish at Practice office" in line for line in north[1]))
        self.assertTrue(any("Start from Practice office · Finish at Provider home" in line for line in north[1]))
        self.assertEqual(tuple(self.planner.history()[0]), original)
        self.assertEqual(self.planner.snapshot(), self.week)

    def test_missing_return_leg_is_never_inferred(self):
        plan = self.result.proposal[0]
        estimates = {**self.week.travel, ("home", plan.order[0]): 3}
        choices = _compare(self.week.first, plan, self.week, estimates)
        self.assertEqual([(s, e) for s, e, _ in choices], [("home", "office"), ("office", "office")])

    def test_deactivation_during_comparison_or_site_switch_hides_results(self):
        def revoke(*args):
            self.practice.home_permissions.clear()
            return _compare(*args)

        with patch("origins._compare", side_effect=revoke):
            self.assertFalse(alternatives(self.planner, self.week, self.result))
        self.assertFalse(alternatives(self.planner, self.week, self.result))
        select_role(self.session, "facility", "N1")
        with self.assertRaises(PermissionError):
            alternatives(self.planner, self.week, self.result)
