from dataclasses import replace
import unittest

from open_practice.registry.dependencies import RetirementEvidence, retirement_blocker


class RetirementEligibilityTest(unittest.TestCase):
    def setUp(self):
        self.clear = RetirementEvidence(ehr_state="none")
        self.linked = RetirementEvidence(ehr_state="active", ehr_target="synthetic-ehr-patient")
        self.pending = RetirementEvidence(ehr_state="pending", ehr_target="synthetic-ehr-patient")

    def blocker(self, duplicate=None, staying=None, **changes):
        inputs = {
            "duplicate_active": True,
            "staying_active": True,
            "same_group": True,
            "future_appointment": False,
        }
        inputs.update(changes)
        return retirement_blocker(duplicate, staying, **inputs)

    def test_an_active_shared_group_and_staying_role_are_required(self):
        self.assertEqual(self.blocker(self.clear, self.clear, same_group=False), "different_identity_groups")
        self.assertEqual(self.blocker(self.clear, self.clear, staying_active=False), "staying_record_inactive")
        self.assertEqual(self.blocker(self.clear, self.clear, duplicate_active=False), "duplicate_record_inactive")

    def test_unavailable_or_indeterminate_dependency_holds(self):
        self.assertEqual(self.blocker(None, self.clear), "dependency_unavailable")
        self.assertEqual(self.blocker(self.clear, None), "dependency_unavailable")
        self.assertEqual(self.blocker(RetirementEvidence(ehr_state="unknown"), self.clear),
                         "dependency_unavailable")
        self.assertEqual(self.blocker(RetirementEvidence(ehr_state="pending"), self.clear),
                         "dependency_unavailable")
        self.assertEqual(self.blocker(replace(self.clear, activity_known=False), self.linked),
                         "dependency_unavailable")

    def test_active_link_precedence_and_pending_withdrawal(self):
        self.assertIsNone(self.blocker(self.clear, self.linked))
        self.assertIsNone(self.blocker(self.clear, self.pending))
        self.assertEqual(self.blocker(self.linked, self.clear), "ehr_link_requires_staying_record")
        self.assertEqual(self.blocker(self.pending, self.clear), "ehr_link_requires_staying_record")
        self.assertEqual(self.blocker(self.pending, self.linked), "pending_ehr_link_requires_withdrawal")
        self.assertEqual(self.blocker(self.pending, self.pending), "pending_ehr_link_requires_withdrawal")

    def test_conflicting_authoritative_targets_are_preserved_for_ehr_review(self):
        different_pending = replace(self.pending, ehr_target="synthetic-other-ehr-patient")
        self.assertEqual(self.blocker(different_pending, self.linked), "ehr_identity_conflict")
        self.assertEqual(self.blocker(replace(different_pending, activity_known=False), self.linked),
                         "ehr_identity_conflict")
        self.assertEqual(self.blocker(self.pending, different_pending), "ehr_identity_conflict")
        self.assertEqual(self.blocker(replace(different_pending, ehr_state="active"), self.linked),
                         "ehr_identity_conflict")

    def test_current_appointments_uncharged_visits_and_unbilled_charges_block(self):
        self.assertEqual(self.blocker(self.clear, self.linked, future_appointment=True), "future_appointment")
        self.assertEqual(self.blocker(replace(self.clear, uncharged_visit=True), self.linked), "uncharged_visit")
        self.assertEqual(self.blocker(replace(self.clear, unbilled_charge=True), self.linked), "unbilled_charge")

    def test_in_flight_claim_and_balance_can_stay_on_the_retired_record(self):
        outstanding = replace(self.clear, claim_in_flight=True, open_balance=True)
        self.assertIsNone(self.blocker(outstanding, self.linked))


if __name__ == "__main__":
    unittest.main()
