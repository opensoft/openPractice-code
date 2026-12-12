"""RED-first tests for immutable, scoped insurance coverage versions."""

from copy import deepcopy
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

from open_practice.registry import coverage
from open_practice.registry.transport import ApiFault


PATIENT = {
    "practice_id": "synthetic-practice",
    "patient_id": "synthetic-patient",
    "party_id": "synthetic-patient-party",
}
VALUES = {
    "payer_party_id": "synthetic-payer",
    "member_id": "synthetic-member-original",
    "group_number": "synthetic-group",
    "subscriber": "self",
    "relationship": "self",
    "priority": "primary",
}


class CoverageVersionTests(TestCase):
    def setUp(self):
        self.rows = []
        self.events = []
        db = Mock()
        db.get_values.side_effect = self.get_rows
        db.get_value.side_effect = self.find_payer
        frappe = SimpleNamespace(db=db, get_doc=self.document)
        scope = patch.dict("sys.modules", {"frappe": frappe})
        scope.start()
        self.addCleanup(scope.stop)
        self.db = db

    def document(self, data):
        def insert(*, set_name, ignore_permissions):
            self.assertTrue(ignore_permissions)
            target = self.rows if data["doctype"] == "Registry Coverage Version" else self.events
            stored = {"name": set_name, **deepcopy(data)}
            target.append(stored)
            return SimpleNamespace(name=set_name)

        return SimpleNamespace(insert=insert)

    def get_rows(self, doctype, filters, fields, *, for_update, order_by, as_dict):
        self.assertEqual(doctype, "Registry Coverage Version")
        self.assertTrue(for_update)
        self.assertTrue(as_dict)
        return [
            row for row in self.rows
            if all(row[key] == value for key, value in filters.items())
        ]

    def find_payer(self, doctype, filters, field, *, for_update):
        self.assertEqual((doctype, field), ("Registry Party", "name"))
        self.assertTrue(for_update)
        if filters == {
            "name": "synthetic-payer", "practice": PATIENT["practice_id"], "kind": "organization"
        }:
            return "synthetic-payer"
        return None

    def create(self, on="2026-01-01", through=None, **values):
        return coverage.change(
            PATIENT, action="create", effective_on=on, effective_through=through,
            values={**VALUES, **values},
        )["result"]

    def test_zero_coverage_and_day_boundaries_preserve_self_pay(self):
        self.assertEqual(coverage.project(PATIENT, as_of="2026-01-01"), [])
        result = self.create(through="2026-01-31")
        self.assertEqual(coverage.project(PATIENT, as_of="2026-01-31")[0]["version_id"],
                         result["version_id"])
        self.assertEqual(coverage.project(PATIENT, as_of="2026-02-01"), [])
        self.assertEqual(result["values"]["subscriber_party_id"], PATIENT["party_id"])
        self.db.commit.assert_not_called()

    def test_primary_versions_are_selected_per_date_in_one_scoped_read(self):
        first = self.create()
        next_day = "2026-01-02"
        second = coverage.change(
            PATIENT, action="revise", fact_id=first["fact_id"], effective_on=next_day,
            values={**VALUES, "group_number": "new-group"},
        )["result"]
        self.create(priority="secondary", member_id="SYNTHETIC-SECONDARY")
        self.db.get_values.reset_mock()
        found = coverage.claim_versions(
            PATIENT, ["2026-01-01", next_day, next_day],
            payer=VALUES["payer_party_id"], member=VALUES["member_id"],
        )
        self.assertEqual(found, {"2026-01-01": first["version_id"], next_day: second["version_id"]})
        self.db.get_values.assert_called_once()
        self.assertEqual(self.db.get_values.call_args.args[1], {
            "practice": PATIENT["practice_id"], "patient": PATIENT["patient_id"],
        })

    def test_primary_claim_match_rejects_missing_wrong_and_ambiguous_coverage(self):
        def select(**args):
            return coverage.claim_versions(PATIENT, ["2026-01-01"], **{
                "payer": VALUES["payer_party_id"], "member": VALUES["member_id"], **args,
            })

        self.create(priority="secondary")
        with self.assertRaisesRegex(ValueError, "primary"):
            select()
        self.create()
        with self.assertRaisesRegex(ValueError, "payer"):
            select(payer="different-payer")
        with self.assertRaisesRegex(ValueError, "member") as raised:
            select(member="wrong-member")
        self.assertNotIn(VALUES["member_id"], str(raised.exception))
        self.assertNotIn("wrong-member", str(raised.exception))
        with self.assertRaisesRegex(ValueError, "subscriber"):
            coverage.claim_versions(
                {**PATIENT, "party_id": "different-party"}, ["2026-01-01"],
                payer=VALUES["payer_party_id"], member=VALUES["member_id"],
            )
        self.rows.append({**self.rows[-1], "fact_id": "duplicate", "name": "duplicate"})
        with self.assertRaisesRegex(ValueError, "primary"):
            select()

    def test_roster_only_compatibility_requires_no_registry_history(self):
        def lookup(day):
            return coverage.claim_versions(PATIENT, [day], payer=None, member=VALUES["member_id"])

        self.assertEqual(lookup("2026-01-01"), {})
        first = self.create(through="2026-01-31")
        with self.assertRaisesRegex(ValueError, "payer"):
            lookup("2026-01-01")
        coverage.change(PATIENT, action="deactivate", fact_id=first["fact_id"], effective_on="2026-01-20")
        for day in ("2025-12-31", "2026-01-20", "2026-02-01"):
            with self.subTest(day=day), self.assertRaisesRegex(ValueError, "primary"):
                lookup(day)

    def test_revising_preserves_used_version_and_emits_dated_event(self):
        original = self.create(through="2026-03-31")
        immutable_row = deepcopy(self.rows[0])
        change = coverage.change(
            PATIENT, action="revise", fact_id=original["fact_id"],
            effective_on="2026-02-01",
            values={**VALUES, "member_id": "synthetic-member-corrected"},
        )
        updated = change["result"]
        self.assertEqual(updated["fact_id"], original["fact_id"])
        self.assertNotEqual(updated["version_id"], original["version_id"])
        self.assertEqual(self.rows[0], immutable_row)
        self.assertEqual(updated["effective_through"], "2026-03-31")
        self.assertEqual(change["before"][0]["version_id"], original["version_id"])
        self.assertEqual(change["after"][0]["effective_through"], "2026-01-31")
        self.assertEqual(change["after"][1]["version_id"], updated["version_id"])
        history = coverage.project(PATIENT, as_of="2026-02-01", include_history=True)
        prior = next(row for row in history if row["version_id"] == original["version_id"])
        self.assertEqual(prior["values"]["member_id"], "synthetic-member-original")
        self.assertEqual(prior["effective_through"], "2026-01-31")
        self.assertEqual(prior["recorded_effective_through"], "2026-03-31")
        self.assertEqual(coverage.project(PATIENT, as_of="2026-02-01"), [updated])
        self.assertEqual(
            (self.events[-1]["patient"], self.events[-1]["kind"], self.events[-1]["affected_from"],
             self.events[-1]["affected_through"], self.events[-1]["version_id"]),
            ("synthetic-patient", "coverage_changed", "2026-02-01", "2026-03-31", updated["version_id"]),
        )
        self.db.commit.assert_not_called()

    def test_same_day_correction_keeps_prior_snapshot_but_only_latest_applies(self):
        original = self.create()
        latest = coverage.change(
            PATIENT, action="revise", fact_id=original["fact_id"], effective_on="2026-01-01",
            values={**VALUES, "member_id": "synthetic-same-day-correction"},
        )["result"]
        history = coverage.project(PATIENT, as_of="2026-01-01", include_history=True)
        self.assertTrue(next(row for row in history if row["version_id"] == original["version_id"])["superseded"])
        self.assertEqual(coverage.project(PATIENT, as_of="2026-01-01"), [latest])

    def test_overlap_same_priority_on_boundary_is_refused_without_new_data(self):
        self.create(through="2026-01-31")
        with self.assertRaises(ApiFault) as rejected:
            self.create(on="2026-01-31")
        self.assertEqual((rejected.exception.status, rejected.exception.code), (409, "coverage_overlap"))
        self.assertEqual((len(self.rows), len(self.events)), (1, 1))
        self.create(on="2026-01-31", priority="secondary")
        self.create(on="2026-02-01")
        self.assertEqual(len(self.rows), 3)

    def test_deactivate_and_reactivate_retains_gap_and_historical_versions(self):
        initial = self.create()
        off = coverage.change(
            PATIENT, action="deactivate", fact_id=initial["fact_id"], effective_on="2026-02-01",
        )["result"]
        self.assertFalse(off["active"])
        self.assertEqual(coverage.project(PATIENT, as_of="2026-02-02"), [])
        on = coverage.change(
            PATIENT, action="reactivate", fact_id=initial["fact_id"], effective_on="2026-03-01"
        )["result"]
        self.assertEqual(on["values"], initial["values"])
        self.assertEqual(coverage.project(PATIENT, as_of="2026-03-01"), [on])
        self.assertEqual(len(coverage.project(PATIENT, as_of="2026-03-01", include_history=True)), 3)

    def test_unknown_fields_wrong_payer_and_unapproved_subscriber_fail_closed(self):
        requests = [
            ({**VALUES, "diagnosis": "synthetic-excluded-value"}, 400, "invalid_request"),
            ({**VALUES, "payer_party_id": "synthetic-foreign-payer"}, 404, "not_found"),
            ({**VALUES, "subscriber": {"party_id": "synthetic-party"}, "relationship": "child"},
             409, "action_held"),
        ]
        for values, status, code in requests:
            with self.subTest(code=code), self.assertRaises(ApiFault) as rejected:
                coverage.change(PATIENT, action="create", effective_on="2026-01-01", values=values)
            self.assertEqual((rejected.exception.status, rejected.exception.code), (status, code))
            self.assertNotIn("synthetic-excluded-value", str(rejected.exception))
        self.assertEqual((self.rows, self.events), ([], []))

    def test_cross_patient_fact_reference_and_backdating_are_held_or_refused(self):
        first = self.create(on="2026-02-01")
        with self.assertRaises(ApiFault) as missing:
            coverage.change(
                {**PATIENT, "patient_id": "synthetic-unrelated-patient"}, action="deactivate",
                fact_id=first["fact_id"], effective_on="2026-03-01",
            )
        self.assertEqual(missing.exception.code, "not_found")
        with self.assertRaises(ApiFault) as backdated:
            coverage.change(PATIENT, action="deactivate", fact_id=first["fact_id"], effective_on="2026-01-31")
        self.assertEqual(backdated.exception.code, "action_held")
        self.assertEqual((len(self.rows), len(self.events)), (1, 1))
