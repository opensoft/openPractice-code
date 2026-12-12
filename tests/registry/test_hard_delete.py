"""Lifetime evidence and confirmation rules before an erroneous role can be removed."""

from datetime import datetime, timedelta
import json
from unittest import TestCase

from open_practice.registry import hard_delete_policy as policy


NOW = datetime(2026, 12, 6, 10)
LIFETIME = (
    "appointment", "thread", "charge", "claim", "statement", "payment", "credit", "refund",
    "eligibility_check", "coverage_use", "ehr_active_link", "ehr_historical_link",
    "accounting_customer", "accounting_posting", "legal_hold", "audit_hold",
)
REGISTRY = ("same_person_link", "identity_review", "duplicate_review")


def report(**overrides):
    return json.dumps({name: overrides.get(name, "absent") for name in LIFETIME})


class HardDeleteEligibilityTests(TestCase):
    def assess(self, payload=None, *, local=(), valid_until=NOW + timedelta(hours=1), source_ref="synthetic-source",
               revision="synthetic-evidence-r1"):
        return policy.assess(local, payload, valid_until=valid_until, now=NOW, source_ref=source_ref, revision=revision)

    def test_each_lifetime_source_independently_stops_removal(self):
        for kind in LIFETIME:
            with self.subTest(kind=kind):
                result = self.assess(report(**{kind: "present"}))
                self.assertEqual(result.blocker, "linked_activity")
                self.assertEqual(result.linked, (kind,))

    def test_registry_activity_still_blocks_when_peer_evidence_is_missing(self):
        for kind in REGISTRY:
            with self.subTest(kind=kind):
                result = self.assess(local=(kind,))
                self.assertEqual(result.blocker, "linked_activity")
                self.assertEqual(result.linked, (kind,))

    def test_missing_unknown_malformed_or_expired_history_stops_removal(self):
        no_hold_status = json.loads(report())
        no_hold_status.pop("audit_hold")
        outcomes = (
            self.assess(),
            self.assess(json.dumps(no_hold_status)),
            self.assess(report(ehr_historical_link="unknown")),
            self.assess(report(coverage_use=True)),
            self.assess('["absent"]'),
            self.assess(report(), valid_until=NOW),
            self.assess(report(), valid_until=None),
            self.assess(report(), source_ref=""),
        )
        for result in outcomes:
            self.assertEqual(result.blocker, "dependency_unavailable")

    def test_confirmation_rechecks_current_activity_and_authoritative_revision(self):
        inspected = self.assess(report())
        self.assertIsNone(inspected.blocker)
        self.assertIsNone(policy.confirmation_blocker(inspected, inspected.basis))
        late_activity = self.assess(report(payment="present"), revision="synthetic-evidence-r2")
        self.assertEqual(policy.confirmation_blocker(late_activity, inspected.basis), "linked_activity")
        replaced_clear = self.assess(report(), revision="synthetic-evidence-r2")
        self.assertEqual(policy.confirmation_blocker(replaced_clear, inspected.basis), "stale_revision")
        expired = self.assess(report(), valid_until=NOW)
        self.assertEqual(policy.confirmation_blocker(expired, inspected.basis), "dependency_unavailable")

    def test_unexpected_activity_fields_or_duplicate_keys_make_the_report_indeterminate(self):
        extra_status = json.loads(report()) | {"synthetic-extra": "absent"}
        duplicate_status = report()[:-1] + ', "charge": "absent"}'
        self.assertEqual(self.assess(json.dumps(extra_status)).blocker, "dependency_unavailable")
        self.assertEqual(self.assess(duplicate_status).blocker, "dependency_unavailable")

