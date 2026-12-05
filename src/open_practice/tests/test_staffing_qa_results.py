"""Verify the durable Staffing QA receipt is scoped and excludes transient data."""

import json
import runpy
from pathlib import Path
from unittest import TestCase
from unittest.mock import Mock, patch


class StaffingQAResultsTest(TestCase):
    def setUp(self):
        self.frappe = Mock()
        self.frappe.session.user = "qa-operator@example.test"
        source = Path(__file__).resolve().parents[1] / "qa_staffing_results.py"
        with patch.dict("sys.modules", {"frappe": self.frappe}):
            self.storage = runpy.run_path(str(source))

    def test_reads_the_original_completed_run_from_the_database_without_redis(self):
        company = "Synthetic Staffing QA"
        booking = {
            "name": "visit-" + "a" * 64, "day": "2026-12-03", "slot": "09:10",
            "location": "clinic", "visit_type": "procedure-rn-10",
        }
        run = {
            "id": "a" * 32, "company": company, "status": "Passed", "updated": 1234,
            "bookings": [booking, dict(booking, name="visit-" + "b" * 64)],
            "events": [{"stage": "confirmed_published_float", "planned_shortfall_rn_minutes": 0}],
            "outcome": {
                "stage": "PASS", "fixture_date": "2026-11-22", "arrival": "09:12",
                "actual_gap_start": "09:10", "actual_gap_end": "09:12", "actual_rn_minutes_short": 2,
            },
        }
        incoming = dict(
            run, authorization={"secret": "fixture-code"},
            events=[dict(run["events"][0], provider_id="fixture-provider-object")],
            outcome=dict(run["outcome"], token="fixture-token"),
        )
        self.storage["save_completed"]("T-13", incoming)
        row = self.frappe.get_doc.call_args.args[0]
        self.assertEqual((row["operator"], row["company"], row["provider"]),
                         (self.frappe.session.user, company, "T-13"))
        self.frappe.get_doc.return_value.insert.assert_called_once_with(
            ignore_permissions=True, ignore_if_duplicate=True, set_name=run["id"],
        )
        self.assertEqual(json.loads(row["result_json"]), run)
        self.frappe.db.get_value.return_value = row["result_json"]
        self.assertEqual(self.storage["latest_completed"]("T-13", company), run)
        self.frappe.db.get_value.assert_called_once_with(
            self.storage["DOCTYPE"],
            {"operator": self.frappe.session.user, "company": company, "provider": "T-13"},
            "result_json", order_by="creation desc, name desc",
        )
        self.frappe.cache.assert_not_called()

    def test_active_runs_cannot_be_saved_as_completed(self):
        with self.assertRaisesRegex(ValueError, "Only completed"):
            self.storage["save_completed"]("T-13", {"status": "Sign in to Teams"})
        self.frappe.get_doc.assert_not_called()
