"""Synthetic controls for the browser, proxy and Frappe diagnostic checks."""

from contextlib import redirect_stdout
from io import StringIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch
from urllib.parse import quote_plus

import bench_acceptance as bench
import open_practice.registry as registry


PATIENT = "synthetic-protected-patient"
TRAFFIC = "POST /api/method/open_practice.registry.api.v1.register_patient 200"


class DiagnosticChecks(TestCase):
    def test_later_workflows_and_encoded_fields_are_checked_without_echo(self):
        for value in ("555-010-0131", "synthetic.guarantor-updated@registry.test", "Synthetic Browser Subscriber",
                      "SYNTHETIC-STAFF-REVIEW-1234", bench.BROWSER_DUPLICATE_NAME, bench.SYNTHETIC_ROSTER_MBI,
                      bench.BROWSER_PATIENT_REVISED_EMAIL, "SYNTHETIC-STAFF-PRONOUNS"):
            for encoded in (value, quote_plus(quote_plus(value)), json.dumps(value).replace("@", r"\u0040"),
                            value.replace("@", r"\x40")):
                with self.assertRaises(AssertionError) as error:
                    bench.check_diagnostic_text("fixture", encoded, PATIENT)
                self.assertNotIn(value, str(error.exception))
                self.assertNotIn(encoded, str(error.exception))

    def test_second_context_reports_nested_console_argument_error_stack_and_url(self):
        for event, data in (
            ("console", SimpleNamespace(text="object", args=[Mock(json_value=lambda: {"nested": [PATIENT]})])),
            ("weberror", SimpleNamespace(error=SimpleNamespace(stack="at synthetic " + PATIENT))),
            ("request", SimpleNamespace(url="https://localhost/api?value=" + PATIENT)),
        ):
            with self.subTest(event=event):
                engine = Mock()
                engine.new_context.side_effect = [Mock(), Mock()]
                browser = bench.DiagnosticBrowser(engine)
                first = browser.new_context()
                second = browser.new_context()
                self.assertIsNot(first, second)
                hooks = {name: fn for (name, fn), _ in second.on.call_args_list}
                hooks[event](data)
                with self.assertRaisesRegex(AssertionError, "synthetic patient ID") as error:
                    browser.check(PATIENT)
                self.assertNotIn(PATIENT, str(error.exception))

    def test_unreadable_console_argument_cannot_count_as_checked(self):
        browser = bench.DiagnosticBrowser(Mock())
        hooks = {name: fn for (name, fn), _ in browser.new_context().on.call_args_list}
        arg = Mock()
        arg.json_value.side_effect = RuntimeError(PATIENT)
        hooks["console"](SimpleNamespace(text="object", args=[arg]))
        with self.assertRaisesRegex(AssertionError, "unreadable") as error:
            browser.check(PATIENT)
        self.assertNotIn(PATIENT, str(error.exception))

    def test_driver_reports_counts_and_preserves_the_native_scan_receipt(self):
        frappe, audit = Mock(), Mock()
        frappe.local.site = bench.SITE
        frappe.conf = {"registry_bench_acceptance": 1}
        frappe.get_all.return_value = [{"method": "route", "error": "safe"}]
        audit.verify_audit_configuration.return_value = {"key_source": "mounted_file", "anchor_access": "private_writable"}
        audit._master_key.return_value = bytes(range(32))
        output = StringIO()
        with TemporaryDirectory() as directory, patch.dict("sys.modules", {"frappe": frappe}), \
                patch.object(registry, "audit", audit, create=True), patch.object(bench.sys, "stdin", StringIO()), \
                patch.object(Path, "read_text", side_effect=[PATIENT, TRAFFIC]), redirect_stdout(output):
            bench.inspect_diagnostics(bench.SITE, str(Path(directory) / "sites"), "patient-id")
        frappe.destroy.assert_called_once()
        line = output.getvalue().strip()
        self.assertTrue(line.startswith("PASS: Bench Frappe logs"))
        self.assertEqual(json.loads(line[line.index("{"):]),
                         {"http": 1, "proxy": 0, "bench_logs": 0, "site_logs": 0, "error_records": 1})
        self.assertNotIn(PATIENT, line)

    def _scan(self, *, http=TRAFFIC, proxy="", app="", rotated="", site="", records=()):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            sites = root / "sites"
            for folder, name, contents in (
                (root, "web.log", app), (root, "web.log.1", rotated), (sites / "qa", "site.log", site),
            ):
                logs = folder / "logs"
                logs.mkdir(parents=True, exist_ok=True)
                (logs / name).write_text(contents, encoding="utf-8")
            return bench.scan_diagnostics(sites, "qa", PATIENT, "synthetic-audit-key", http, proxy, records)

    def test_empty_surfaces_are_distinct_from_populated_controls(self):
        self.assertEqual(self._scan(), {"http": 1, "proxy": 0, "bench_logs": 0, "site_logs": 0, "error_records": 0})
        records = [dict(method="safe", error="status"), dict(method="", error="")]
        self.assertEqual(self._scan(proxy="notice", app="ok", rotated="ok", site="ok", records=records),
                         {"http": 1, "proxy": 1, "bench_logs": 2, "site_logs": 1, "error_records": 1})
        with self.assertRaisesRegex(AssertionError, "registration traffic"):
            self._scan(http="no requests")

    def test_each_log_path_fails_without_repeating_marker(self):
        for channel in ("http", "proxy", "app", "rotated", "site", "method", "error"):
            with self.subTest(channel=channel):
                args = {channel: TRAFFIC + " " + PATIENT}
                if channel in {"method", "error"}:
                    args = {"records": [{"method": "", "error": "", channel: PATIENT}]}
                with self.assertRaisesRegex(AssertionError, "synthetic patient ID") as error:
                    self._scan(**args)
                self.assertNotIn(PATIENT, str(error.exception))
