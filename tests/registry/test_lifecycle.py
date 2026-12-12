"""Portable checks for the patient activity date boundary."""

from datetime import date
import unittest

from open_practice.registry import lifecycle_dates


class LifecycleActivityTests(unittest.TestCase):
    def test_last_day_is_billable_and_the_next_day_is_refused(self):
        self.assertTrue(lifecycle_dates.allows_activity(
            "2025-01-14", active=False, deactivated_on=date(2025, 1, 15),
        ))
        self.assertTrue(lifecycle_dates.allows_activity(
            date(2025, 1, 15), active=False, deactivated_on="2025-01-15",
        ))
        self.assertFalse(lifecycle_dates.allows_activity(
            "2025-01-16", active=False, deactivated_on="2025-01-15",
        ))

    def test_reactivation_preserves_prior_inactive_service_dates(self):
        history = [("2025-01-15", "2025-02-01"), ("2025-03-15", "2025-04-01")]
        for day, allowed in (
            ("2025-01-15", True), ("2025-01-31", False), ("2025-02-01", True),
            ("2025-03-15", True), ("2025-03-16", False), ("2025-04-01", True),
        ):
            with self.subTest(day=day):
                self.assertEqual(
                    lifecycle_dates.allows_activity(day, active=True, closed_periods=history), allowed,
                )

    def test_an_inactive_legacy_role_without_a_cutoff_refuses_activity(self):
        self.assertFalse(lifecycle_dates.allows_activity("2025-01-15", active=False))

    def test_future_reactivation_never_reopens_the_gap(self):
        history = [("2025-01-15", "2025-02-01")]
        self.assertFalse(lifecycle_dates.allows_activity(
            "2025-01-20", active=True, closed_periods=history,
        ))
        self.assertTrue(lifecycle_dates.allows_activity(
            "2025-02-01", active=True, closed_periods=history,
        ))
