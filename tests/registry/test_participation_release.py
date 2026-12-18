"""Synthetic participation decisions, independent of any Frappe site or payer."""

from dataclasses import FrozenInstanceError, fields, replace
from datetime import date, datetime, timedelta
from decimal import Decimal
from unittest import TestCase
from unittest.mock import Mock

from open_practice.participation_release import (
    Approval, HeldCharge, Outcome, ParticipationKey, plan_release,
)


class ParticipationReleaseTest(TestCase):
    def setUp(self):
        self.key = ParticipationKey(
            "demo-practice", "demo-office", "demo-alf", "demo-clinician",
            "test-entity", "EI", "test-id", "test-payer", "MB", "test-product", "test-renderer",
        )
        self.first = date(2026, 11, 24)
        self.next = self.first + timedelta(days=1)
        self.approval = Approval(self.key, "test-evidence", self.first, self.next)
        self.charge = HeldCharge("test-case", self.key, "test-visit", self.first, "60", 2500)

    def item(self, n, **changes):
        return replace(self.charge, case_id=f"test-case-{n}", appointment=f"test-visit-{n}", **changes)

    def test_each_participation_dimension_is_required_and_exact(self):
        for field in fields(self.key):
            with self.subTest(field=field.name):
                other = replace(self.key, **{field.name: "different"})
                scrub = Mock(return_value=True)
                result = plan_release(self.approval, [self.item(1, key=other)], scrub)
                self.assertEqual(result.cases(Outcome.OTHER_PARTICIPATION), ("test-case-1",))
                self.assertFalse(result.needs_disposition)
                scrub.assert_not_called()
                for value in (None, "", " ", " alias"):
                    with self.assertRaises(ValueError):
                        replace(self.key, **{field.name: value})

    def test_inclusive_effective_and_term_dates_and_review_remainder(self):
        rows = [self.item(i, service_day=self.first + timedelta(days=i)) for i in (-1, 0, 1, 2)]
        checked = []
        result = plan_release(self.approval, reversed(rows), lambda c: checked.append(c) is None)
        self.assertEqual(checked, rows[1:3])
        self.assertEqual(result.cases(Outcome.ELIGIBLE), ("test-case-0", "test-case-1"))
        self.assertEqual(result.cases(Outcome.BEFORE_EFFECTIVE), ("test-case--1",))
        self.assertEqual(result.cases(Outcome.AFTER_TERM), ("test-case-2",))
        self.assertEqual(result.cents(Outcome.ELIGIBLE), 5000)
        self.assertTrue(result.needs_disposition)
        self.assertEqual(result.approval, self.approval)
        self.assertEqual(result, plan_release(self.approval, rows, lambda _: True))

    def test_open_ended_and_single_day(self):
        later = self.item(2, service_day=self.next)
        for through, count in [(None, 2), (self.first, 1), (self.next, 2)]:
            result = plan_release(replace(self.approval, through=through), [self.charge, later], lambda _: True)
            self.assertEqual(len(result.cases(Outcome.ELIGIBLE)), count)
            self.assertEqual(result.needs_disposition, count == 1)

    def test_cents_and_failures_remain_attached_to_the_right_charge(self):
        rows = [self.item(i, cents=i) for i in range(1, 26)]
        result = plan_release(self.approval, rows, lambda c: c.cents % 2 == 0)
        self.assertEqual(result.cents(Outcome.ELIGIBLE), 156)
        self.assertEqual(result.cents(Outcome.RECHECK_FAILED), 169)
        self.assertEqual(len(result.cases(Outcome.RECHECK_FAILED)), 13)
        self.assertEqual({c for c, _ in result.decisions}, set(rows))

    def test_only_a_positive_scrub_can_release(self):
        for answer in (None, 1, "yes", False, (), {"ok": True}):
            result = plan_release(self.approval, [self.charge], lambda _: answer)
            self.assertFalse(result.cases(Outcome.ELIGIBLE))
            self.assertEqual(result.cases(Outcome.RECHECK_FAILED), ("test-case",))

    def test_service_failure_returns_no_partial_plan(self):
        scrub = Mock(side_effect=[True, RuntimeError("site unavailable")])
        with self.assertRaisesRegex(RuntimeError, "site unavailable"):
            plan_release(self.approval, [self.item(1), self.item(2)], scrub)
        self.assertEqual(scrub.call_count, 2)

    def test_duplicate_or_unknown_input_stops_before_any_scrub(self):
        scrub = Mock(return_value=True)
        for extra in (self.charge, replace(self.charge, cents=5000), None, {}):
            with self.assertRaises(ValueError):
                plan_release(self.approval, [self.charge, extra], scrub)
        with self.assertRaises(ValueError):
            plan_release(None, [self.charge], scrub)
        scrub.assert_not_called()

    def test_rejects_invalid_charge_totals_and_unresolved_terms(self):
        for amount in (0, -1, True, 1.0, Decimal("0.01"), "100"):
            with self.assertRaises(ValueError):
                replace(self.charge, cents=amount)
        for field in ("case_id", "appointment", "place_of_service", "service_day", "key"):
            with self.assertRaises(ValueError):
                replace(self.charge, **{field: None})
        with self.assertRaises(ValueError):
            replace(self.charge, service_day=datetime(2026, 11, 24))

    def test_approval_requires_dated_evidence(self):
        for changes in (
            {"through": self.first - timedelta(days=1)}, {"key": None}, {"evidence_ref": " "},
            {"effective": None}, {"effective": datetime(2026, 11, 24)}, {"through": "2026-12-01"},
        ):
            with self.assertRaises(ValueError):
                replace(self.approval, **changes)

    def test_no_work_and_replaying_only_outstanding_cases(self):
        scrub = Mock(return_value=True)
        empty = plan_release(self.approval, [], scrub)
        self.assertEqual(empty.decisions, ())
        self.assertFalse(empty.needs_disposition)
        scrub.assert_not_called()
        held = self.item(1, service_day=self.first - timedelta(days=1))
        first = plan_release(self.approval, [self.charge, held], scrub)
        retry = plan_release(self.approval, [held], scrub)
        self.assertEqual(first.cases(Outcome.BEFORE_EFFECTIVE), retry.cases(Outcome.BEFORE_EFFECTIVE))
        self.assertFalse(retry.cases(Outcome.ELIGIBLE))
        scrub.assert_called_once_with(self.charge)

    def test_decision_does_not_mutate_held_terms_or_print_identifiers(self):
        result = plan_release(self.approval, [self.charge], lambda _: True)
        with self.assertRaises(FrozenInstanceError):
            result.decisions[0][0].cents = 5000
        for value in (self.key.tax_id, self.key.rendering_npi, self.charge.appointment, self.charge.case_id):
            self.assertNotIn(value, repr(result))
