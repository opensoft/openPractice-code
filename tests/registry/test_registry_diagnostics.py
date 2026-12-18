"""Synthetic controls for the browser, proxy and Frappe diagnostic checks."""

from contextlib import redirect_stdout
from hashlib import sha256
from io import StringIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import MagicMock, Mock, patch
from urllib.parse import quote_plus

import bench_acceptance as bench
import open_practice.registry as registry


PATIENT = "synthetic-protected-patient"
SELF_NUMBER = "f9b28c01d6c5461380f9dc8580cea4a8"
RESERVED_ONLY = "1" * 32
ISSUED_ONLY = "2" * 32
HISTORY_ONLY = "3" * 32
REMOVED_ONLY = "5" * 32
DIGESTS = sorted(sha256(value.encode()).hexdigest() for value in (
    SELF_NUMBER, RESERVED_ONLY, ISSUED_ONLY, HISTORY_ONLY, REMOVED_ONLY,
))
TRAFFIC = "POST /api/method/open_practice.registry.api.v1.register_patient 200"


class DiagnosticChecks(TestCase):
    def test_later_workflows_and_encoded_fields_are_checked_without_echo(self):
        for value in ("202-555-0131", "synthetic.guarantor-updated@registry.test", "Synthetic Browser Subscriber",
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
            bench.SYNTHETIC_ROSTER_MBI, bench.SYNTHETIC_CORRECTED_MBI,
            # Keep the legacy diagnostic detector without constructing a new roster.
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
                        capture.check(refs, account_digests=DIGESTS)
                    with self.assertRaises(AssertionError) as server_error:
                        self._scan(proxy=payload, patient_ids=refs)
                    for error in (browser_error, server_error):
                        self.assertNotIn(marker, str(error.exception))
                        self.assertNotIn(payload, str(error.exception))

    def _inventory(self, frappe, audit, records=()):
        frappe.local.site = bench.SITE
        frappe.conf = {"registry_bench_acceptance": 1}
        frappe.db.get_value.return_value = ("practice", "party", SELF_NUMBER)
        frappe.db.exists.side_effect = lambda doctype, filters: filters == {
            "Registry Guarantor Account": {"practice": "practice", "party": "party", "name": SELF_NUMBER},
            "Registry Guarantor Assignment": {
                "practice": "practice", "patient": PATIENT, "guarantor_party": "party",
                "relationship": "self", "account_ref": SELF_NUMBER,
            },
        }[doctype]
        audit._open_anchor.return_value = MagicMock()
        audit._independent_frames.return_value = {"removals": {"receipt": {"tombstone": {"removed_rows": [
            ["Registry Patient Role", "removed-role"], ["Registry Guarantor Account", REMOVED_ONLY],
        ]}}}}
        rows = {
            ("Registry Patient Role", "self_account_ref"): [None, "", SELF_NUMBER, RESERVED_ONLY],
            ("Registry Guarantor Account", "name"): [SELF_NUMBER, ISSUED_ONLY, bench.GUARANTOR_ACCOUNT],
            ("Registry Guarantor Assignment", "account_ref"): [SELF_NUMBER, HISTORY_ONLY, "synthetic-paged-account-01"],
            ("Error Log", None): records,
        }
        frappe.get_all.side_effect = lambda doctype, **kw: rows[doctype, kw.get("pluck")]
        return rows

    def test_disposable_inventory_fingerprints_reserved_issued_and_historical_accounts(self):
        frappe, audit = Mock(), Mock()
        rows = self._inventory(frappe, audit)
        self.assertEqual(bench.diagnostic_account_digests(frappe, audit, PATIENT), DIGESTS)
        frappe.db.get_value.assert_called_once_with("Registry Patient Role", PATIENT,
                                                    ["practice", "party", "self_account_ref"])
        for values in rows.values():
            if SELF_NUMBER in values:
                values.remove(SELF_NUMBER)
                with self.assertRaisesRegex(AssertionError, "self account history"):
                    bench.diagnostic_account_digests(frappe, audit, PATIENT)
                values.append(SELF_NUMBER)
        rows["Registry Guarantor Account", "name"].append("unrecognized-number")
        with self.assertRaisesRegex(AssertionError, "account format") as error:
            bench.diagnostic_account_digests(frappe, audit, PATIENT)
        self.assertNotIn("unrecognized-number", str(error.exception))
        frappe.local.site = "other.test"
        frappe.PermissionError = PermissionError
        frappe.get_all.reset_mock()
        with self.assertRaises(PermissionError):
            bench.diagnostic_account_digests(frappe, audit, PATIENT)
        frappe.get_all.assert_not_called()

    def test_site_wide_matches_do_not_prove_the_registered_patients_self_assignment(self):
        frappe, audit = Mock(), Mock()
        self._inventory(frappe, audit)
        for unrelated in ("Registry Guarantor Account", "Registry Guarantor Assignment"):
            frappe.db.exists.side_effect = lambda doctype, filters: doctype != unrelated
            with self.assertRaisesRegex(AssertionError, "self account history"):
                bench.diagnostic_account_digests(frappe, audit, PATIENT)
        frappe.get_all.assert_not_called()

    def test_removed_account_in_a_rotated_log_is_detected_from_verified_removal_only(self):
        frappe, audit = Mock(), Mock()
        rows = self._inventory(frappe, audit)
        self.assertFalse(any(REMOVED_ONLY in values for values in rows.values()))
        digests = bench.diagnostic_account_digests(frappe, audit, PATIENT)
        with self.assertRaisesRegex(AssertionError, "synthetic guarantor account") as error:
            self._scan(rotated=REMOVED_ONLY, digests=digests)
        self.assertNotIn(REMOVED_ONLY, str(error.exception))
        audit._decrypt_value.assert_not_called()
        audit._independent_frames.return_value = {"removals": {}}
        with self.assertRaisesRegex(AssertionError, "standalone account removal"):
            bench.diagnostic_account_digests(frappe, audit, PATIENT)

    def test_account_inventory_cannot_silently_disappear_or_send_raw_numbers(self):
        for invalid in (None, [], [SELF_NUMBER], [DIGESTS[0], None], DIGESTS[0], ["z" * 64]):
            with self.assertRaisesRegex(AssertionError, "account fingerprints"):
                bench.DiagnosticBrowser(Mock()).check(PATIENT, account_digests=invalid)
            with self.assertRaisesRegex(AssertionError, "account fingerprints"):
                self._scan(digests=invalid)

    def test_account_numbers_reach_both_scans_without_flagging_unrelated_request_ids(self):
        self._check_diagnostic_markers((
            SELF_NUMBER, SELF_NUMBER.upper(), RESERVED_ONLY, ISSUED_ONLY, HISTORY_ONLY,
            "abc" + SELF_NUMBER + "def", bench.GUARANTOR_ACCOUNT + "-browser", "synthetic-paged-account-01",
        ), (PATIENT,))
        safe = "request=" + "4" * 32 + " synthetic-accountant-conflict"
        browser = bench.DiagnosticBrowser(Mock())
        browser.urls.append("https://registry.test/?" + safe)
        browser.check(PATIENT, account_digests=DIGESTS)
        self.assertEqual(self._scan(app=safe)["bench_logs"], 1)

    def test_account_numbers_in_nested_console_and_page_error_stack(self):
        for event, data in (
            ("console", SimpleNamespace(text="object", args=[Mock(json_value=lambda: {"nested": [RESERVED_ONLY]})])),
            ("weberror", SimpleNamespace(error=SimpleNamespace(stack="at synthetic " + SELF_NUMBER))),
        ):
            with self.subTest(event=event):
                capture = bench.DiagnosticBrowser(Mock())
                hooks = {name: fn for (name, fn), _ in capture.new_context().on.call_args_list}
                hooks[event](data)
                with self.assertRaisesRegex(AssertionError, "synthetic guarantor account") as error:
                    capture.check(PATIENT, account_digests=DIGESTS)
                for marker in (SELF_NUMBER, RESERVED_ONLY, *DIGESTS):
                    self.assertNotIn(marker, str(error.exception))

    def test_native_handoff_rejects_missing_repeated_and_blank_patient_references(self):
        refs = (PATIENT, "opaque-qa-1", "opaque-qa-2", "opaque-qa-3", "opaque-qa-4")
        for invalid in (refs[:1], refs[:-1], (*refs[:-1], PATIENT), (*refs[:-1], " "), (*refs, "extra")):
            with self.assertRaisesRegex(AssertionError, "five distinct") as error:
                bench.require_browser_patient_ids(invalid)
            self.assertNotIn(PATIENT, str(error.exception))

    def test_driver_scans_each_line_of_the_synthetic_patient_reference_file(self):
        frappe, audit = Mock(), Mock()
        self._inventory(frappe, audit)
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
                    browser.check(PATIENT, account_digests=DIGESTS)
                self.assertNotIn(PATIENT, str(error.exception))

    def test_unreadable_console_argument_cannot_count_as_checked(self):
        browser = bench.DiagnosticBrowser(Mock())
        hooks = {name: fn for (name, fn), _ in browser.new_context().on.call_args_list}
        arg = Mock()
        arg.json_value.side_effect = RuntimeError(PATIENT)
        hooks["console"](SimpleNamespace(text="object", args=[arg]))
        with self.assertRaisesRegex(AssertionError, "unreadable") as error:
            browser.check(PATIENT, account_digests=DIGESTS)
        self.assertNotIn(PATIENT, str(error.exception))

    def test_driver_reports_counts_and_preserves_the_native_scan_receipt(self):
        frappe, audit = Mock(), Mock()
        self._inventory(frappe, audit, [{"method": "route", "error": "safe"}])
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

    def _scan(self, *, patient_ids=PATIENT, http=TRAFFIC, proxy="", app="", rotated="", site="", records=(),
              digests=DIGESTS):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            sites = root / "sites"
            for folder, name, contents in (
                (root, "web.log", app), (root, "web.log.1", rotated), (sites / "qa", "site.log", site),
            ):
                logs = folder / "logs"
                logs.mkdir(parents=True, exist_ok=True)
                (logs / name).write_text(contents, encoding="utf-8")
            return bench.scan_diagnostics(sites, "qa", patient_ids, "synthetic-audit-key", http, proxy, records,
                                          account_digests=digests)

    def test_empty_surfaces_are_distinct_from_populated_controls(self):
        self.assertEqual(self._scan(), {"http": 1, "proxy": 0, "bench_logs": 0, "site_logs": 0, "error_records": 0})
        records = [dict(method="safe", error="status"), dict(method="", error="")]
        self.assertEqual(self._scan(proxy="notice", app="ok", rotated="ok", site="ok", records=records),
                         {"http": 1, "proxy": 1, "bench_logs": 2, "site_logs": 1, "error_records": 1})
        with self.assertRaisesRegex(AssertionError, "registration traffic"):
            self._scan(http="no requests")

    def test_each_log_path_fails_without_repeating_marker(self):
        for channel in ("http", "proxy", "app", "rotated", "site", "method", "error"):
            for marker, label in ((PATIENT, "patient ID"), (SELF_NUMBER, "guarantor account")):
                with self.subTest(channel=channel, label=label):
                    args = {channel: TRAFFIC + " " + marker}
                    if channel in {"method", "error"}:
                        args = {"records": [{"method": "", "error": "", channel: marker}]}
                    with self.assertRaisesRegex(AssertionError, "synthetic " + label) as error:
                        self._scan(**args)
                    for value in (marker, *DIGESTS):
                        self.assertNotIn(value, str(error.exception))
