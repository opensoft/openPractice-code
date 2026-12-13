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

    def test_payer_preferred_name_reaches_both_diagnostic_scans(self):
        self._check_diagnostic_markers(("Synthetic Staff Alias", "synthetic staff alias"), (PATIENT,))

    def test_payer_projection_rejects_misplaced_fields_and_language_outside_the_subscriber_loop(self):
        from claimlab.x837p import parse
        from open_practice.billing import prepare_test_batch
        from open_practice.frozen_837p import freeze_837p, render_frozen_837p
        from open_practice.test_subscriber_roster import load_approved_synthetic_roster
        from open_practice.tests.test_billing import FLU_SETTINGS, NOW, SYNTHETIC_ROSTER_CSV, sample_flu_case

        with TemporaryDirectory() as folder:
            path = Path(folder) / "roster.csv"
            path.write_text(SYNTHETIC_ROSTER_CSV, encoding="utf-8")
            roster = load_approved_synthetic_roster(path, "LOCAL-IDENTITY-ACCEPTANCE")
        case = {**sample_flu_case("60"), "synthetic_roster_sha256": roster.sha256}
        options = {"control_number": 121, "now": NOW}
        data = prepare_test_batch(FLU_SETTINGS, [case], roster=roster, **options)
        billing, private = freeze_837p(data, **options)
        segments = parse(render_frozen_837p(billing, private).decode("ascii"))

        def verify(rows):
            bench._check_frozen_subscriber(rows, billing, private, bench.SYNTHETIC_ROSTER_MBI)

        verify(segments)
        for code in ("ES", "es"):
            with self.assertRaises(AssertionError):
                verify([*segments, ["LUI", "LD", code]])
        for record in (billing, private):
            with patch.dict(record, {"language": "es"}), self.assertRaises(AssertionError):
                verify(segments)
        index = next(i for i, row in enumerate(segments) if row[0] == "DMG")
        with patch.dict(private, {str(index): ["D8", "19500101", "M"]}), self.assertRaises(AssertionError):
            verify(segments)
        billing["segments"][index][-1] = "F"
        with self.assertRaises(AssertionError):
            verify(segments)
        private[str(index)].pop()
        with self.assertRaises(AssertionError):
            verify(segments)

    def test_duplicate_and_lifecycle_markers_reach_both_diagnostic_scans(self):
        extra = tuple(f"opaque-qa-{i}" for i in range(4))
        refs = (PATIENT, *extra)
        markers = (
            bench.BROWSER_DUPLICATE_RECORD, bench.BROWSER_STAYING_RECORD,
            bench.BOOKED_DUPLICATE, bench.BOOKED_STAYING, bench.BROWSER_REVIEW_PATIENT,
            "Synthetic Booked Duplicate", "Synthetic Booked Staying",
            "Synthetic Browser Lifecycle Historical", "Synthetic Browser Lifecycle Remove",
            "Synthetic Browser Lifecycle Dependent", *refs,
        )
        self._check_diagnostic_markers(markers, refs)

    def test_seeded_surname_reaches_both_diagnostic_scans(self):
        self._check_diagnostic_markers(("Registry Demo", "Synthetic Registry Demo"), (PATIENT,))

    def test_generated_roster_and_rehearsal_fields_reach_both_diagnostic_scans(self):
        markers = (
            *(f"9AA0AA0AA{i:02d}" for i in range(1, 26)),
            *("VAXTEST" + suffix for suffix in "ABCDEFGHIJKLMNOPQRSTUVWXY"),
            *(f"SYNTH{i:06d}" for i in range(1, 26)),
            *(f"DEMO-PATIENT{i}" for i in range(1, 26)),
            "VERSIONTEST", "FAMILYTEST", "SURVIVORTEST", "REVISEDTEST",
            "20 EXAMPLE AVE", "25 QA AVENUE", "1950-01-01", "19500101",
            "1985-02-14", "19850214", "SYNTH00001", "SYNTH00260", "SYNTH99999",
        )
        self._check_diagnostic_markers(markers, (PATIENT,))

    def _check_diagnostic_markers(self, markers, refs):
        for index, marker in enumerate(markers):
            # Force two decoding passes, including for URL-safe IDs.
            encoded = "".join(f"%25{ord(ch):02X}" for ch in marker)
            for payload in (marker, encoded):
                with self.subTest(index=index, encoded=payload != marker):
                    capture = bench.DiagnosticBrowser(Mock())
                    capture.urls.append("https://registry.test/?unexpected=" + payload)
                    with self.assertRaises(AssertionError) as browser_error:
                        capture.check(refs)
                    with self.assertRaises(AssertionError) as server_error:
                        self._scan(proxy=payload, patient_ids=refs)
                    for error in (browser_error, server_error):
                        self.assertNotIn(marker, str(error.exception))
                        self.assertNotIn(payload, str(error.exception))

    def test_native_handoff_rejects_missing_repeated_and_blank_patient_references(self):
        refs = (PATIENT, "opaque-qa-1", "opaque-qa-2", "opaque-qa-3", "opaque-qa-4")
        for invalid in (refs[:1], refs[:-1], (*refs[:-1], PATIENT), (*refs[:-1], " "), (*refs, "extra")):
            with self.assertRaisesRegex(AssertionError, "five distinct") as error:
                bench.require_browser_patient_ids(invalid)
            self.assertNotIn(PATIENT, str(error.exception))

    def test_driver_scans_each_line_of_the_synthetic_patient_reference_file(self):
        frappe, audit = Mock(), Mock()
        frappe.local.site = bench.SITE
        frappe.conf = {"registry_bench_acceptance": 1}
        frappe.get_all.return_value = []
        audit.verify_audit_configuration.return_value = {"key_source": "mounted_file", "anchor_access": "private_writable"}
        audit._master_key.return_value = bytes(range(32))
        refs = [PATIENT, "opaque-qa-1", "opaque-qa-2", "opaque-qa-3", "opaque-qa-4"]
        with TemporaryDirectory() as directory, patch.dict("sys.modules", {"frappe": frappe}), \
                patch.object(registry, "audit", audit, create=True), patch.object(bench.sys, "stdin", StringIO(refs[-1])), \
                patch.object(Path, "read_text", side_effect=["\n".join(refs), TRAFFIC]), redirect_stdout(StringIO()):
            with self.assertRaisesRegex(AssertionError, "synthetic patient ID") as error:
                bench.inspect_diagnostics(bench.SITE, str(Path(directory) / "sites"), "patient-id")
        frappe.destroy.assert_called_once()
        self.assertNotIn(refs[-1], str(error.exception))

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
        refs = "\n".join([PATIENT, "opaque-qa-1", "opaque-qa-2", "opaque-qa-3", "opaque-qa-4"])
        with TemporaryDirectory() as directory, patch.dict("sys.modules", {"frappe": frappe}), \
                patch.object(registry, "audit", audit, create=True), patch.object(bench.sys, "stdin", StringIO()), \
                patch.object(Path, "read_text", side_effect=[refs, TRAFFIC]), redirect_stdout(output):
            bench.inspect_diagnostics(bench.SITE, str(Path(directory) / "sites"), "patient-id")
        frappe.destroy.assert_called_once()
        line = output.getvalue().strip()
        self.assertTrue(line.startswith("PASS: Bench Frappe logs"))
        self.assertEqual(json.loads(line[line.index("{"):]),
                         {"http": 1, "proxy": 0, "bench_logs": 0, "site_logs": 0, "error_records": 1})
        self.assertNotIn(PATIENT, line)

    def _scan(self, *, patient_ids=PATIENT, http=TRAFFIC, proxy="", app="", rotated="", site="", records=()):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            sites = root / "sites"
            for folder, name, contents in (
                (root, "web.log", app), (root, "web.log.1", rotated), (sites / "qa", "site.log", site),
            ):
                logs = folder / "logs"
                logs.mkdir(parents=True, exist_ok=True)
                (logs / name).write_text(contents, encoding="utf-8")
            return bench.scan_diagnostics(sites, "qa", patient_ids, "synthetic-audit-key", http, proxy, records)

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
