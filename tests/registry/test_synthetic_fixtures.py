"""Validate the manifest consumed by the standalone registry bench."""

import ast
import copy
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch, sentinel
from urllib.parse import quote_plus

import bench_acceptance as bench
from bench_acceptance import (
    BROWSER_PATIENT_EMAIL, BROWSER_PATIENT_FAMILY, BROWSER_PATIENT_GIVEN, BROWSER_PATIENT_PREFERRED,
    BROWSER_PATIENT_REVISED_EMAIL, FIXTURE_MANIFEST_PATH, check_diagnostic_text, load_fixture_manifest,
)


class SyntheticFixtureTests(unittest.TestCase):
    def setUp(self):
        self.manifest = json.loads(FIXTURE_MANIFEST_PATH.read_text(encoding="utf-8"))

    def test_repository_manifest_passes(self):
        self.assertEqual(load_fixture_manifest(FIXTURE_MANIFEST_PATH), self.manifest)

    def test_rejects_invalid_scope_dates_audit_and_dependency_values(self):
        invalid = (
            (("practices", 0, "user"), "synthetic.registrar@example.com", "reserved registry.test"),
            (("practices", 0, "practice"), "unmarked-practice", "opaque synthetic IDs"),
            (("practices", 1, "roster_binding"), self.manifest["practices"][0]["roster_binding"], "distinct"),
            (("practices", 0, "access_token"), "unused-fixture-value", "unexpected fields"),
            (("dates", "birth_date"), "1990-02-31", "valid ISO dates"),
            (("dates", "corrected_birth_date"), "1990-01-14", "chronological order"),
            (("audit", "patient_name"), "Unmarked Patient", "synthetic display names"),
            (("dependencies", "openhr_site"), "https://test.example.com", "opaque synthetic IDs"),
            (("dependencies", "lifetime_overrides", "seed-unknown-lifetime"), {"audit_hold": "absent"},
             "lifetime cases"),
        )
        with TemporaryDirectory() as directory:
            path = Path(directory) / "invalid.json"
            for field_path, value, message in invalid:
                with self.subTest(field=field_path):
                    manifest = copy.deepcopy(self.manifest)
                    parent = manifest
                    for key in field_path[:-1]:
                        parent = parent[key]
                    parent[field_path[-1]] = value
                    path.write_text(json.dumps(manifest), encoding="utf-8")
                    with self.assertRaisesRegex(ValueError, message):
                        load_fixture_manifest(path)

    def test_seeded_user_fields_roles_and_email_side_effects(self):
        for email, role, token in (
            (bench.REGISTRAR, None, True),
            (bench.SETUP_ONLY, bench.SETUP_ROLE, False),
            (bench.SYSTEM_MANAGER, "System Manager", False),
            (bench.DESK_ONLY, "OpenPractice Scheduler", False),
            ("synthetic.upgrade-biller@registry.test", "OpenPractice Test Biller", False),
            (bench.OTHER_REGISTRAR, None, False),
        ):
            with self.subTest(role=role, token=token):
                frappe, passwords = Mock(), Mock()
                frappe.get_doc.return_value.insert.return_value.name = email
                with patch.dict("sys.modules", {"frappe.utils.password": passwords}), patch.object(
                    bench, "credentials", return_value=(sentinel.key, sentinel.secret),
                ) as credentials:
                    bench.seed_user(frappe, email, sentinel.password, role=role, api_token=token)
                fields = {"doctype": "User", "email": email, "first_name": "Synthetic",
                          "last_name": "Registry Demo", "enabled": 1, "send_welcome_email": 0}
                if role:
                    fields["roles"] = [{"role": role}]
                if token:
                    fields.update(api_key=sentinel.key, api_secret=sentinel.secret)
                    credentials.assert_called_once_with(sentinel.password)
                else:
                    credentials.assert_not_called()
                frappe.get_doc.assert_called_once_with(fields)
                frappe.get_doc.return_value.insert.assert_called_once_with(ignore_permissions=True)
                passwords.update_password.assert_called_once_with(email, sentinel.password)

    def test_direct_seed_rejects_unmarked_or_external_accounts_before_writing(self):
        frappe, passwords = Mock(), Mock()
        with patch.dict("sys.modules", {"frappe.utils.password": passwords}), patch.object(
            bench, "credentials", return_value=(sentinel.key, sentinel.secret),
        ) as credentials:
            for index, value in enumerate((None, "", "person@registry.test", "synthetic.staff@example.invalid",
                                           "synthetic.staff@registry.test.example.invalid", bench.REGISTRAR + "\n")):
                with self.subTest(index=index):
                    with self.assertRaises(ValueError) as error:
                        bench.seed_user(frappe, value, sentinel.password, role="System Manager", api_token=True)
                    self.assertEqual(str(error.exception),
                                     "Registry fixture actors must use reserved registry.test addresses.")
        credentials.assert_not_called()
        frappe.get_doc.assert_not_called()
        passwords.update_password.assert_not_called()

    def test_browser_patient_fields_carry_their_own_markers(self):
        for field in ("GIVEN", "FAMILY", "PREFERRED"):
            value = getattr(bench, "BROWSER_PATIENT_" + field)
            self.assertTrue(value.startswith("Synthetic "), field)
        for field in ("EMAIL", "REVISED_EMAIL"):
            value = getattr(bench, "BROWSER_PATIENT_" + field)
            self.assertTrue(value.startswith("synthetic.") and value.endswith("@registry.test"), field)

    def test_browser_preflight_refuses_unmarked_and_reused_values_without_echo(self):
        invalid = {
            "GIVEN": "Unmarked", "FAMILY": "Unmarked", "PREFERRED": "Unmarked",
            "EMAIL": "synthetic.fixture@example.invalid", "REVISED_EMAIL": BROWSER_PATIENT_EMAIL,
            "ORIGINAL_MEMBER_ID": "UNMARKED", "MEMBER_ID": "SYNTHETIC-",
            "CONFLICT_MEMBER_ID": bench.BROWSER_PATIENT_MEMBER_ID,
            "SCHEDULED_MEMBER_ID": bench.BROWSER_PATIENT_MEMBER_ID,
            "FUTURE_MEMBER_ID": bench.BROWSER_PATIENT_SCHEDULED_MEMBER_ID,
        }
        for field, value in invalid.items():
            with self.subTest(field=field), patch.object(bench, "BROWSER_PATIENT_" + field, value):
                with self.assertRaises(ValueError) as failure:
                    bench.check_browser_patient_fixture()
                self.assertTrue(value not in str(failure.exception), field)

    def test_ehr_seed_surnames_are_marked_even_when_displayed_alone(self):
        # Both site helpers run only inside a bench. Check the constant parts
        # of their seed expressions without importing either clinical app.
        root = Path(__file__).resolve().parents[2]
        for path, minimum in (("tests/registry/site_ehr_link.py", 3),
                              ("deploy/practicelab/ehr_site_qa.py", 1)):
            tree = ast.parse((root / path).read_text(encoding="utf-8"))
            fields = {"last_name", "family"}
            values = [node.value for node in ast.walk(tree)
                      if isinstance(node, ast.keyword) and node.arg in fields]
            for node in ast.walk(tree):
                if isinstance(node, ast.Dict):
                    values.extend(value for key, value in zip(node.keys, node.values)
                                  if isinstance(key, ast.Constant) and key.value in fields)
            self.assertGreaterEqual(len(values), minimum, path)
            for value in values:
                with self.subTest(path=path, line=value.lineno):
                    parts = value.values if isinstance(value, ast.JoinedStr) else [value]
                    text = " ".join(part.value for part in parts
                                    if isinstance(part, ast.Constant) and isinstance(part.value, str))
                    self.assertRegex(text, r"(?i)\b(demo|synthetic)\b")

    def test_rejects_duplicate_json_fields(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "duplicate.json"
            path.write_text('{"practices": [], "practices": []}', encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "duplicate fields"):
                load_fixture_manifest(path)


class DiagnosticFixtureTests(unittest.TestCase):
    def test_accepts_status_and_endpoint_without_patient_data(self):
        check_diagnostic_text(
            "proxy", "POST /api/method/open_practice.registry.api.v1.register_patient 200", "synthetic-patient-id",
        )

    def test_rejects_raw_and_encoded_values_without_printing_them(self):
        patient_id = "synthetic-patient-id"
        password = "synthetic+test!password"
        root_password = "synthetic+root!password"
        audit_key = "synthetic-audit-key"
        examples = (
            ("email address", BROWSER_PATIENT_EMAIL),
            ("patient ID", patient_id),
            ("test password", password),
            ("database root password", root_password),
            ("audit key", audit_key),
        )
        with patch.dict(os.environ, {
            "REGISTRY_TEST_PASSWORD": password, "REGISTRY_DB_ROOT_PASSWORD": root_password,
        }):
            for category, value in examples:
                for logged in (value.upper(), quote_plus(value)):
                    with self.subTest(category=category):
                        with self.assertRaises(AssertionError) as error:
                            check_diagnostic_text("proxy", f"received {logged}", patient_id, audit_key=audit_key)
                        self.assertEqual(str(error.exception), f"proxy exposed a synthetic {category}")

    def test_rejects_split_name_fields_and_revised_contact_values(self):
        for field, value, category in (
            ("given", [BROWSER_PATIENT_GIVEN], "given name"),
            ("family", BROWSER_PATIENT_FAMILY, "family name"),
            ("preferred_name", BROWSER_PATIENT_PREFERRED, "preferred name"),
            ("address", BROWSER_PATIENT_REVISED_EMAIL, "revised email address"),
            ("scheduled", bench.BROWSER_PATIENT_SCHEDULED_MEMBER_ID, "scheduled member ID"),
            ("future", bench.BROWSER_PATIENT_FUTURE_MEMBER_ID, "future member ID"),
        ):
            with self.subTest(field=field):
                with self.assertRaisesRegex(AssertionError, f"console exposed a synthetic {category}$"):
                    check_diagnostic_text("console", json.dumps({field: value}), "synthetic-patient-id")
