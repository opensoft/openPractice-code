"""Synthetic direct and hub scheduling inputs, with no live exchange."""

from dataclasses import replace
from datetime import datetime, timedelta, timezone
from unittest import TestCase

from open_practice.scheduling_facts import DurationFact, Link, Source, resolve_duration


NOW = datetime(2027, 1, 4, 8, tzinfo=timezone.utc)
AGE = timedelta(hours=24)
SCOPE = ("practice", "A", "A1")
DIRECT = Source(*SCOPE, "openChart", "openChart")
HUB = Source(*SCOPE, "openHealthHub", "synthetic-ehr")
LINK = Link(HUB, 2, verified=True, approved=True)
FACT = DurationFact(HUB, 2, NOW, 15)


def evaluate(fact=FACT, link=LINK, **options):
    options.setdefault("now", NOW)
    options.setdefault("max_age", AGE)
    options.setdefault("current", lambda: link)
    return resolve_duration(*SCOPE, fact, **options)


class SchedulingFactsTests(TestCase):
    def test_route_unavailable_on_either_read_preserves_override(self):
        for failure in (1, 2):
            checks = 0

            def current():
                nonlocal checks
                checks += 1
                if checks == failure:
                    raise TimeoutError
                return LINK

            self.assertEqual(evaluate(current=current, override=30).minutes, 30)
            checks = 0
            self.assertEqual(evaluate(current=current).status, "review")

    def test_unrepresentable_utc_observation_requires_review(self):
        edge = datetime.min.replace(tzinfo=timezone(timedelta(hours=1)))
        self.assertEqual(evaluate(replace(FACT, observed_at=edge)).status, "review")

    def test_approved_direct_and_hub_inputs_are_independent(self):
        direct = replace(FACT, source=DIRECT, value=20)
        direct_link = replace(LINK, source=DIRECT)
        self.assertEqual(evaluate().minutes, 15)
        self.assertEqual(evaluate(direct, direct_link).minutes, 20)
        self.assertEqual(evaluate(direct).status, "review")
        self.assertEqual(evaluate(link=direct_link).status, "review")
        self.assertIsNone(evaluate(link=replace(LINK, approved=False)).minutes)
        self.assertEqual(evaluate(direct, direct_link).status, "accepted")

    def test_older_hub_revision_and_stale_time_cannot_shorten_a_provider_override(self):
        old = replace(FACT, revision=1, observed_at=NOW - AGE - timedelta(seconds=1))
        result = evaluate(old, override=30)
        self.assertEqual((result.minutes, result.status, result.conflict), (30, "override", True))
        for reason in ("revision", "stale", "conflicts", "retained"):
            self.assertIn(reason, result.reason)
        self.assertIsNone(evaluate(old).minutes)
        self.assertTrue(evaluate(override=30).conflict)
        self.assertFalse(evaluate(override=15).conflict)

    def test_missing_input_or_disabled_route_preserves_manual_planning(self):
        def no_lookup():
            self.fail("No source is needed when no estimate was supplied.")

        self.assertEqual(evaluate(None, current=no_lookup).status, "review")
        self.assertEqual(evaluate(None, current=no_lookup, override=30).minutes, 30)
        self.assertIsNone(evaluate(link=None).minutes)
        result = evaluate(link=None, override=30)
        self.assertEqual(result.minutes, 30)
        self.assertIn("route", result.reason)
        self.assertFalse(result.conflict)

    def test_unverified_or_unapproved_links_reveal_no_estimate_details(self):
        for change in ({"approved": False}, {"verified": False}, {"verified": 1}, {"approved": 1},
                       {"revision": 0}, {"revision": True}):
            link = replace(LINK, **change)
            inaccessible = evaluate(link=link, override=30)
            self.assertEqual(inaccessible, evaluate(replace(FACT, value=30), link, override=30))
            self.assertIsNone(evaluate(link=link).minutes)
            self.assertFalse(inaccessible.conflict)
            for private in ("A1", "synthetic-ehr", "15"):
                self.assertNotIn(private, inaccessible.reason)

    def test_even_matching_metadata_cannot_expand_recipient_scope_purpose_or_schema(self):
        for change in (
            {"practice": "other"}, {"site": "B"}, {"patient": "A2"},
            {"recipient": "openCRM"}, {"recipient": "routing-provider"},
            {"purpose": "marketing"}, {"dataset": "chart"}, {"schema": "unknown"},
            {"via": "openChart"}, {"via": "unapproved"}, {"system": " "},
        ):
            with self.subTest(change=change):
                source = replace(HUB, **change)
                result = evaluate(replace(FACT, source=source), replace(LINK, source=source))
                self.assertEqual((result.status, result.minutes), ("review", None))

    def test_invalid_revision_units_or_amount_cannot_be_used_as_minutes(self):
        for change in (
            {"revision": 1}, {"revision": 3}, {"revision": 2.0}, {"revision": True},
            {"unit": "seconds"}, {"unit": None}, {"value": 0}, {"value": -5},
            {"value": True}, {"value": 15.5}, {"value": 1441}, {"value": None},
        ):
            fact = replace(FACT, **change)
            self.assertIsNone(evaluate(fact).minutes)
            self.assertEqual(evaluate(fact, override=30).minutes, 30)

    def test_freshness_is_inclusive_at_limit_and_compares_instants(self):
        observed = (NOW - AGE).astimezone(timezone(timedelta(hours=-7)))
        self.assertEqual(evaluate(replace(FACT, observed_at=observed)).minutes, 15)
        for invalid in (None, NOW.replace(tzinfo=None), NOW + AGE, observed - timedelta(microseconds=1)):
            result = evaluate(replace(FACT, observed_at=invalid))
            self.assertIsNone(result.minutes)
            self.assertTrue(result.reason)

    def test_final_recheck_rejects_revision_or_route_changes_and_revoked_approval(self):
        for updated in (None, replace(LINK, revision=3), replace(LINK, verified=False),
                        replace(LINK, source=DIRECT), replace(LINK, approved=1)):
            reads = iter((LINK, updated))
            result = evaluate(current=lambda: next(reads))
            self.assertIsNone(result.minutes)
            self.assertIn("changed", result.reason)

    def test_access_denied_during_review_exposes_only_the_manual_duration(self):
        reads = []

        def read():
            if reads:
                raise PermissionError("Synthetic private identifier")
            reads.append(LINK)
            return LINK

        result = evaluate(current=read, override=30)
        self.assertEqual((result.minutes, result.conflict), (30, False))
        self.assertIn("not authorized", result.reason)
        self.assertNotIn("private", result.reason)

    def test_invalid_local_clock_policy_or_override_is_rejected(self):
        for invalid in ({"now": NOW.replace(tzinfo=None)}, {"max_age": 1}, {"max_age": timedelta(0)},
                        {"override": False}, {"override": 0}, {"override": 1441}):
            with self.assertRaises(ValueError):
                evaluate(**invalid)
