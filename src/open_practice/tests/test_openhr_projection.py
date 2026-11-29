"""Regression tests for native scheduling projections without a running Frappe site."""

import importlib.util
import json
import runpy
import sys
from datetime import datetime, time, timezone
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch


PROJECTION = Path(__file__).resolve().parents[3] / "integrations/openhr_ext/openhr_ext"


class NativeProjectionTest(TestCase):
    def setUp(self):
        def throw(message):
            raise ValueError(message)

        frappe = ModuleType("frappe")
        frappe.throw = throw
        utilities = ModuleType("frappe.utils")
        utilities.get_datetime = datetime.fromisoformat
        utilities.get_time = time.fromisoformat
        utilities.getdate = Mock()
        utilities.get_system_timezone = Mock()
        spec = importlib.util.spec_from_file_location("native_scheduling_fixture", PROJECTION / "native_scheduling.py")
        self.native = importlib.util.module_from_spec(spec)
        with patch.dict(sys.modules, {"frappe": frappe, "frappe.utils": utilities}):
            spec.loader.exec_module(self.native)
        self.scope = SimpleNamespace(roster_series="synthetic", time_zone="UTC", work_date="2026-11-26")

    def test_shift_type_hook_blocks_hour_changes_used_by_submitted_assignments(self):
        hooks = runpy.run_path(str(PROJECTION / "hooks.py"))["doc_events"]
        self.assertEqual(hooks["Shift Type"]["validate"], "openhr_ext.native_scheduling.protect_shift_type_hours")
        original = {"start_time": "09:10:00", "end_time": "09:20:00"}
        current = dict(original)
        doc = Mock()
        doc.name = "procedure"
        doc.get.side_effect = current.get
        doc.get_doc_before_save.return_value = original
        with patch.object(self.native, "_rows", return_value=[{"name": "published-shift"}]) as rows:
            self.native.protect_shift_type_hours(doc)
            rows.assert_not_called()
            current["start_time"] = "09:12:00"
            with self.assertRaisesRegex(ValueError, "Create a new Shift Type"):
                self.native.protect_shift_type_hours(doc)
            self.assertEqual(rows.call_args.args[1], {
                "shift_type": "procedure", "docstatus": 1, "status": "Active",
                self.native.ROSTER_LINK: ["is", "set"],
            })
            rows.return_value = []
            self.native.protect_shift_type_hours(doc)

    def test_approved_work_survives_roster_removal_until_attendance_is_withdrawn(self):
        class Row(SimpleNamespace):
            def __getitem__(self, field):
                return getattr(self, field)

        def assignment(ref):
            return {"source_shift_assignment": ref, "staff_id": ref,
                    "role": "RN", "qualification": "procedure-qualified", "location": "Denver"}

        original = SimpleNamespace(assignments_json=json.dumps([assignment("a"), assignment("b")]))
        revised = SimpleNamespace(name="revised", assignments_json=json.dumps([assignment("a")]))
        records = [
            Row(name=f"attendance-{ref}", status="Present", in_time="2026-11-26T09:10:00",
                out_time="2026-11-26T09:20:00", **{self.native.ATTENDANCE_LINK: ref})
            for ref in ("a", "b")
        ]

        def read(doctype, filters, fields, **options):
            if doctype == self.native.ROSTER:
                self.assertEqual(filters, {"roster_series": "synthetic", "docstatus": 1})
                return [original, revised]
            return [row for row in records if row[self.native.ATTENDANCE_LINK] in filters[self.native.ATTENDANCE_LINK][1]]

        with (
            patch.object(self.native, "_rows", side_effect=read),
            patch.object(self.native, "_latest", return_value=None) as latest,
            patch.object(self.native, "_submit") as submit,
        ):
            self.native._sync_attendance(self.scope, revised)
            saved = submit.call_args.args[1]
            self.assertEqual(saved["roster_revision"], "revised")
            self.assertEqual([row["staff_id"] for row in json.loads(saved["worked_intervals_json"])], ["a", "b"])
            latest.return_value = SimpleNamespace(**saved)
            records.pop()
            self.native._sync_attendance(self.scope, revised)
            saved = submit.call_args.args[1]
            self.assertEqual(saved["sequence_number"], 2)
            self.assertEqual([row["staff_id"] for row in json.loads(saved["worked_intervals_json"])], ["a"])
            self.assertEqual(json.loads(saved["exceptions_json"]), [])

    def test_new_roster_revision_does_not_move_backward_with_the_wall_clock(self):
        first = SimpleNamespace(sequence_number=1, assignments_json="[]", recorded_at_iso="2026-11-26T09:12:00+00:00")
        with (
            patch.object(self.native, "_current_roster", return_value=first),
            patch.object(self.native, "_native_assignments", return_value=[{"staff_id": "a"}]),
            patch.object(self.native, "_submit") as submit,
            patch.object(self.native, "_sync_attendance"),
            patch.object(self.native, "datetime", wraps=datetime) as clock,
        ):
            clock.now.return_value = datetime(2026, 11, 26, 9, 10, tzinfo=timezone.utc)
            self.native._sync_roster(self.scope, "Synthetic revision")
        saved = submit.call_args.args[1]
        self.assertEqual(saved["sequence_number"], 2)
        self.assertEqual(saved["recorded_at_iso"], first.recorded_at_iso)
