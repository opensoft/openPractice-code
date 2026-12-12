"""Bench-free regression tests for workspace and smoke account provisioning."""
import os
import runpy
import sys
from pathlib import Path
from unittest import TestCase
from unittest.mock import MagicMock, patch


APP = Path(__file__).resolve().parents[1]


class ProvisioningTest(TestCase):
    def setUp(self):
        self.frappe = MagicMock()
        self.frappe.conf = {"open_practice_practicelab": 1}
        self.frappe.session.user = "Administrator"
        self.functions = MagicMock()
        modules = {"frappe": self.frappe, "frappe.query_builder.functions": self.functions}
        replacements = patch.dict(sys.modules, modules)
        replacements.start()
        self.addCleanup(replacements.stop)
        self.desk = runpy.run_path(str(APP / "frappe_session_desk.py"))
        self.smoke = runpy.run_path(str(APP / "practicelab_smoke.py"))

    def test_workspace_next_position_and_existing_workspace(self):
        self.frappe.db.exists.side_effect = [False, True]
        query = self.frappe.qb.from_.return_value
        query.select.return_value.run.return_value = [(9,)]
        self.desk["seed_workspace"]()
        self.desk["seed_workspace"]()
        self.functions.Max.assert_called_once_with(self.frappe.qb.DocType.return_value.sequence_id)
        query.select.assert_called_once_with(self.functions.Max.return_value)
        self.frappe.db.get_value.assert_not_called()
        self.frappe.get_doc.return_value.insert.assert_called_once()
        page = self.frappe.get_doc.call_args.args[0]
        self.assertEqual(page["sequence_id"], 10)
        self.assertEqual(page["roles"], [{"role": "OpenPractice Scheduler"}])
        self.assertEqual(page["shortcuts"][0]["url"], "/practice")

    def test_first_workspace(self):
        self.frappe.db.exists.return_value = False
        self.frappe.qb.from_.return_value.select.return_value.run.return_value = [(None,)]
        self.desk["seed_workspace"]()
        self.assertEqual(self.frappe.get_doc.call_args.args[0]["sequence_id"], 1)

    @patch.dict(os.environ, PRACTICELAB_SMOKE_PASSWORD="SYN-TEST-ONLY")
    def test_scheduler_guard(self):
        for user in ("scheduler@example.invalid", "other@example.org", "scheduler@example.org.test",
                     "scheduler@external.test", "scheduler@external.test@example.org"):
            os.environ["PRACTICELAB_SMOKE_USER"] = user
            with self.assertRaises(ValueError):
                self.smoke["create_user"]()
        self.frappe.get_doc.assert_not_called()
        os.environ["PRACTICELAB_SMOKE_USER"] = "scheduler@example.org"
        self.smoke["create_user"]()
        self.frappe.get_doc.return_value.insert.assert_called_once()
        account = self.frappe.get_doc.call_args.args[0]
        self.assertEqual(account["email"], "scheduler@example.org")
        self.assertEqual(account["send_welcome_email"], 0)
        self.assertEqual(account["roles"], [{"role": "OpenPractice Scheduler"}])
