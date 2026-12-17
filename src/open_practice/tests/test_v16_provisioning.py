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

    def test_new_patient_name_parts_are_marked_and_existing_patients_are_untouched(self):
        db = self.frappe.db
        db.exists.side_effect = lambda dt, name: name in {"demo-02", "clinic"}
        self.desk["seed"]()
        records = [call.args[0] for call in self.frappe.get_doc.call_args_list]
        self.assertEqual(len(records), 3)
        for patient in records:
            for field in ("first_name", "last_name"):
                self.assertRegex(patient[field], r"(?i)\b(demo|synthetic)\b")
        inserts = self.frappe.get_doc.return_value.insert.call_args_list
        self.assertEqual([call.kwargs["set_name"] for call in inserts], ["demo-01", "demo-03", "demo-04"])
        db.exists.side_effect = None
        db.exists.return_value = True
        self.desk["seed"]()
        self.assertEqual(self.frappe.get_doc.call_count, 3)
        db.set_value.assert_not_called()

    def test_first_workspace(self):
        self.frappe.db.exists.return_value = False
        self.frappe.qb.from_.return_value.select.return_value.run.return_value = [(None,)]
        self.desk["seed_workspace"]()
        self.assertEqual(self.frappe.get_doc.call_args.args[0]["sequence_id"], 1)

    def test_existing_connector_must_match_without_creating_a_second_manager(self):
        modules = {"frappe.custom.doctype.custom_field.custom_field": MagicMock(),
                   "frappe.installer": MagicMock(), "frappe.utils": MagicMock()}
        with patch.dict(sys.modules, modules):
            check = runpy.run_path(str(APP / "practicelab_onboarding_smoke.py"))["_connector_exists"]
        current = "qa-company-connector@example.org"
        legacy = "qa-company-connector@example.invalid"
        users = set()
        self.frappe.db.exists.side_effect = lambda dt, email: email in users
        account = self.frappe.get_doc.return_value
        account.enabled = True
        account.api_key = "synthetic-key"
        account.get_password.return_value = "synthetic-secret"
        self.frappe.get_roles.return_value = ["System Manager"]
        self.assertFalse(check("synthetic-key", "synthetic-secret"))
        for email in (current, legacy):
            users.clear()
            users.add(email)
            account.name = email
            self.assertTrue(check("synthetic-key", "synthetic-secret"))
            self.frappe.get_doc.assert_called_with("User", email)
            for key, secret in (("other", "synthetic-secret"), ("synthetic-key", "other")):
                with self.assertRaises(RuntimeError):
                    check(key, secret)
        account.enabled = False
        with self.assertRaises(RuntimeError):
            check("synthetic-key", "synthetic-secret")
        account.enabled = True
        self.frappe.get_roles.return_value = []
        with self.assertRaises(RuntimeError):
            check("synthetic-key", "synthetic-secret")
        users.add(current)
        with self.assertRaisesRegex(RuntimeError, "Multiple"):
            check("synthetic-key", "synthetic-secret")
        account.insert.assert_not_called()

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
        for field in ("first_name", "last_name"):
            self.assertRegex(account[field], r"(?i)\b(demo|synthetic)\b")
        self.assertEqual(account["send_welcome_email"], 0)
        self.assertEqual(account["roles"], [{"role": "OpenPractice Scheduler"}])
