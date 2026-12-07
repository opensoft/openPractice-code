"""Verify the durable Staffing QA receipt is scoped and excludes transient data."""

import json
import runpy
from datetime import timezone
from pathlib import Path
from unittest import TestCase
from unittest.mock import MagicMock, Mock, patch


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
        self.frappe.db.sql.return_value = [(row["result_json"],)]
        self.assertEqual(self.storage["latest_completed"]("T-13", company), run)
        sql, args = self.frappe.db.sql.call_args.args
        self.assertIn("JSON_EXTRACT(result_json, '$.updated')", sql)
        self.assertEqual(args, (self.frappe.session.user, company, "T-13"))
        self.frappe.cache.assert_not_called()

    def test_active_runs_cannot_be_saved_as_completed(self):
        with self.assertRaisesRegex(ValueError, "Only completed"):
            self.storage["save_completed"]("T-13", {"status": "Sign in to Teams"})
        self.frappe.get_doc.assert_not_called()


    def test_private_provider_fields_are_removed_from_new_and_existing_failures(self):
        detail = "Graph /schedule/shifts/provider-object failed, request provider-request."
        run = {
            "id": "a" * 32, "company": "Synthetic Staffing QA", "status": "Failed",
            "updated": 1234, "bookings": [], "events": [], "detail": detail,
        }
        self.storage["save_completed"]("T-13", run)
        row = self.frappe.get_doc.call_args.args[0]
        self.assertNotIn("provider-object", row["result_json"])
        self.frappe.db.sql.return_value = [(json.dumps(run),)]
        self.assertEqual(
            self.storage["latest_completed"]("T-13", run["company"])["detail"],
            self.storage["FAILED_DETAIL"],
        )


class StaffingQACompletionTest(TestCase):
    def setUp(self):
        self.frappe = Mock()
        self.frappe.whitelist.side_effect = lambda **_: lambda fn: fn
        self.frappe.request.method = "POST"
        storage = Mock()
        storage.EVENT_FIELDS = ()
        storage.TIMED_OUT_DETAIL = "The QA run timed out. Start it again."
        storage.public_failure_detail.side_effect = lambda detail: detail
        storage.completed_snapshot.side_effect = (
            lambda result: {field: value for field, value in result.items() if field != "authorization"}
        )
        source = Path(__file__).resolve().parents[1] / "frappe_staffing_qa.py"

        class LockError(Exception):
            pass

        modules = {
            "redis.exceptions": Mock(LockError=LockError),
            "frappe": self.frappe, "open_practice.qa_staffing_results": storage,
            "open_practice.frappe_practice_onboarding": Mock(), "open_practice.frappe_session_desk": Mock(),
            "open_practice.qa_staffing_bookings": Mock(),
            "open_practice.session_desk_staffing": Mock(SCHEDULE_ZONE=timezone.utc),
        }
        with patch.dict("sys.modules", modules):
            namespace = runpy.run_path(str(source))
        self.runtime = namespace["overview"].__globals__
        self.runtime["_require"] = Mock()
        self.runtime["_company"] = Mock(return_value="Synthetic Staffing QA")
        self.runtime["latest_completed"] = Mock(return_value=None)
        self.result = {
            "id": "a" * 32, "company": "Synthetic Staffing QA", "status": "Queued",
            "updated": 0, "bookings": [], "events": [],
        }
        self.frappe.cache.get_value.return_value = self.result.copy()
        self.frappe.cache.lock.return_value = MagicMock()

    def test_persistence_error_still_leaves_a_terminal_cache_result(self):
        save = self.runtime["save_completed"]
        save.side_effect = RuntimeError("database unavailable")
        with self.assertRaisesRegex(RuntimeError, "database unavailable"):
            self.runtime["_finish"]("T-13", self.result, "Passed", outcome={"stage": "PASS"})
        key, result = self.frappe.cache.set_value.call_args.args
        self.assertTrue(key.endswith(":T-13"))
        self.assertEqual(result["status"], "Passed")
        self.assertEqual(result["id"], self.result["id"])
        self.assertNotIn("authorization", result)

    def test_duplicate_delivery_leaves_the_run_and_authorization_for_the_winner(self):
        self.frappe.cache.lock.return_value.__enter__.side_effect = self.runtime["LockError"]()
        self.runtime["run_job"]("T-13", self.result["id"])
        self.runtime["save_completed"].assert_not_called()
        self.frappe.cache.delete_value.assert_not_called()
        self.frappe.cache.set_value.assert_not_called()

    def test_authorized_post_saves_timeout_and_get_stays_read_only(self):
        def read(key, **_):
            return self.result.copy() if key.endswith(":T-13") else None

        self.frappe.cache.get_value.side_effect = read
        self.frappe.request.method = "GET"
        self.assertEqual(self.runtime["overview"]()["runs"]["T-13"]["status"], "Failed")
        self.runtime["save_completed"].assert_not_called()
        self.frappe.request.method = "POST"
        expired = self.runtime["overview"]()["runs"]["T-13"]
        self.assertEqual(expired["status"], "Failed")
        self.assertEqual(expired["id"], self.result["id"])
        self.assertEqual(expired["detail"], self.runtime["TIMED_OUT_DETAIL"])
        self.runtime["save_completed"].assert_called_once_with(
            "T-13", {field: value for field, value in expired.items() if field != "authorization"},
        )

    def test_post_retries_a_cached_terminal_result_after_database_recovery(self):
        finished = dict(self.result, status="Passed", updated=10, outcome={"stage": "PASS"})
        self.frappe.cache.get_value.side_effect = (
            lambda key, **_: finished if key.endswith(":T-13") else None
        )
        self.assertEqual(self.runtime["overview"]()["runs"]["T-13"], finished)
        self.runtime["save_completed"].assert_called_once_with("T-13", finished)
