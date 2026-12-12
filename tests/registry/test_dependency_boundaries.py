import unittest
from unittest.mock import patch

from open_practice.registry import privacy
from open_practice.registry.dependencies import RetirementEvidence, ehr_targets_conflict


class RegistryDependencyBoundaryTest(unittest.TestCase):
    def test_conflicts_require_two_different_known_targets(self):
        active = RetirementEvidence("active", "synthetic-ehr-a")
        pending = RetirementEvidence("pending", "synthetic-ehr-b", activity_known=False)
        self.assertTrue(ehr_targets_conflict(active, pending))
        self.assertTrue(ehr_targets_conflict(pending, active))
        self.assertFalse(ehr_targets_conflict(active, RetirementEvidence("pending", "synthetic-ehr-a")))
        self.assertFalse(ehr_targets_conflict(active, RetirementEvidence("none")))
        self.assertFalse(ehr_targets_conflict(active, RetirementEvidence("unknown", "synthetic-ehr-b")))
        self.assertFalse(ehr_targets_conflict(active, None))

    def test_peer_projection_contains_only_effective_restriction_codes(self):
        instructions = {
            "patient-party": [self.instruction("own", "no_voicemail", "own@example.test")],
            "linked-party": [self.instruction("linked", "alternate_channel_only", "linked@example.test")],
            "excepted-party": [self.instruction(
                "excepted", "no_email", "excepted@example.test",
                role_exception={"role": "patient", "effective_on": "2026-01-01", "effective_through": "2026-02-01"},
            )],
        }
        with (
            patch.object(privacy, "project", side_effect=lambda _practice, party, _day: (instructions[party], [])),
            patch.object(privacy.same_person, "protected_members", return_value=set(instructions)),
        ):
            self.assertEqual(
                privacy.export_restriction_codes("practice", "patient-party", "patient", "2026-01-15"),
                ["alternate_channel_only", "no_voicemail"],
            )
            self.assertEqual(
                privacy.export_restriction_codes("practice", "patient-party", "patient", "2026-02-02"),
                ["alternate_channel_only", "no_email", "no_voicemail"],
            )

    @staticmethod
    def instruction(ref, code, address, **values):
        return {"version_id": ref, "values": {
            "restrictions": [code], "alternate_channels": {"email": {"address": address}}, **values,
        }}


class ChargeReconciliationPolicyTest(unittest.TestCase):
    def test_existing_charge_dates_require_two_record_owners(self):
        from open_practice.registry.dependencies import ChargeHistory, shared_charge_dates

        left = [ChargeHistory("2026-01-02", "one", "first", "2026-04-01"),
                ChargeHistory("2026-01-03", "two", "second")]
        right = [ChargeHistory("2026-01-02", "old", "third", "2026-03-01"),
                 ChargeHistory("2026-01-03", "other-unbilled", None)]
        self.assertEqual(shared_charge_dates(left, right), {"2026-01-02": "2026-03-01"})
        self.assertEqual(shared_charge_dates(left, None), {})

    def test_new_resource_cannot_bypass_same_date_charge(self):
        from open_practice.registry.dependencies import ChargeHistory, charge_hold

        history = [ChargeHistory("2026-01-02", "previous-resource", "charge-a", "2026-03-01")]
        self.assertEqual(charge_hold(history, "2026-01-02", "new-resource", filing_on="2026-04-01"),
                         ("same_date", "2026-03-01"))
        self.assertIsNone(charge_hold(history, "2026-01-03", "new-resource"))
        self.assertEqual(charge_hold(None, "2026-01-02", "new-resource"), ("dependency_unavailable", None))

    def test_original_duplicate_encounter_requires_void_and_rebill(self):
        from open_practice.registry.dependencies import ChargeHistory, charge_hold

        history = [ChargeHistory("2026-01-02", "previous-resource", "charge-a", "2026-03-01")]
        self.assertEqual(
            charge_hold(history, "2026-01-03", "previous-resource", retired_into_patient=True),
            ("void_rebill", "2026-03-01"),
        )
        self.assertIsNone(charge_hold(history, "2026-01-03", "previous-resource"))

class GatewayRetirementPolicyTest(unittest.TestCase):
    def test_replacement_requires_verified_identity_and_matching_link_result(self):
        from open_practice.registry.dependencies import GatewayLink, gateway_handoff_action

        account = ("synthetic-healthlinc", "healthlinc", "synthetic-person")
        old = GatewayLink("active", "prior-link", account)
        absent = GatewayLink("none")
        new = GatewayLink("active", "replacement-link", account, "queued-request")

        self.assertEqual(gateway_handoff_action(old, None), "held")
        self.assertEqual(gateway_handoff_action(old, absent), "awaiting_verification")
        self.assertEqual(gateway_handoff_action(old, absent, verified=True), "request_replacement")
        self.assertEqual(gateway_handoff_action(old, absent, request_ref="queued-request"), "awaiting_replacement")
        self.assertEqual(gateway_handoff_action(old, new, request_ref="different-request"), "awaiting_replacement")
        self.assertEqual(gateway_handoff_action(old, new, request_ref="queued-request"), "revoke_prior")
        self.assertEqual(gateway_handoff_action(old, new), "revoke_prior")
        self.assertEqual(gateway_handoff_action(old, GatewayLink("active", "prior-link", account)), "held")
        self.assertEqual(gateway_handoff_action(old, GatewayLink("active", "other",
                         ("another-issuer", "healthlinc", "synthetic-person"))), "held")
        self.assertEqual(gateway_handoff_action(GatewayLink("revoked", "prior-link", account), new), "link_revoked")

    def test_inactive_access_preserves_safety_and_waits_for_delivered_grace(self):
        from datetime import datetime, timedelta, timezone
        from open_practice.registry.dependencies import GatewayNotice, inactive_gateway_access

        delivered = datetime(2026, 1, 1, tzinfo=timezone.utc)
        now = delivered + timedelta(days=7)
        safety = {"urgent_escalation", "billing_contact", "own_records_access"}
        clinical = {"clinical_messaging_nonurgent", "medical_ai_consult"}
        baseline = clinical | {"scheduling_new_nonurgent"}
        for notice in (None, GatewayNotice("approved-policy", 86400),
                       GatewayNotice(None, 86400, delivered),
                       GatewayNotice("approved-policy", 86400, now - timedelta(minutes=1)),
                       GatewayNotice("approved-policy", 86400, delivered, now + timedelta(seconds=1))):
            self.assertEqual(inactive_gateway_access(baseline, notice, now), {
                "granted": sorted(safety | clinical),
                "withheld": {"scheduling_new_nonurgent": "registry_inactive"},
            })
        elapsed = GatewayNotice("approved-policy", 86400, delivered)
        self.assertEqual(inactive_gateway_access(baseline, elapsed, now), {
            "granted": sorted(safety), "withheld": dict.fromkeys(baseline, "registry_inactive"),
        })
        self.assertEqual(inactive_gateway_access({"scheduling_new_nonurgent"}, None, now)["granted"], sorted(safety))
