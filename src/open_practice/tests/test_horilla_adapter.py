"""T-16 conformance against the Horilla HR 2.4.0 attendance wire format."""

import json
from dataclasses import replace
from datetime import date, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
from time import monotonic, sleep
from unittest import TestCase
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

from open_practice.horilla_adapter import HorillaAttendanceAdapter, HorillaAttendanceError, HorillaWorker
from open_practice.horilla_approvals import APPROVAL_CONTRACT
from open_practice.staff_schedule_provider import OpenShiftRequest, StaffScheduleEvidence
from open_practice.staffing_demand import calculate_demand, summarize_demand
from open_practice.staffing_variance import RosterSnapshot, StaffingAssignment, TimeWindow, compare_staffing
from open_practice.tests.qa_staffing import T13_STAFFING, load_qa_run
from open_practice.tests.staff_provider_conformance import StaffingConformance
from open_practice.tests.test_staffing_demand import DENVER_STANDARD_TIME, at, overlapping_procedures


PATH = "/api/v1/attendance/attendance/list/validated"
PERIOD = TimeWindow(at(9, 0), at(9, 30))
PROCEDURE = TimeWindow(at(9, 10), at(9, 20))
RUN = load_qa_run(T13_STAFFING)
FIRST, CALLOUT = (staff_id for staff_id, worker in RUN.items() if worker.assignment == "scheduled")
FLOAT, = (staff_id for staff_id, worker in RUN.items() if worker.assignment == "float")
WORKERS = {
    employee: HorillaWorker(staff, RUN[staff].role, RUN[staff].specialty)
    for employee, staff in zip((101, 102, 103), (FIRST, CALLOUT, FLOAT), strict=True)
}


def attendance(ref, employee, start, end, *, validated=True, total=None):
    minutes = int((end - start).total_seconds() // 60) if end is not None else 0
    return {
        "id": ref,
        "employee_id": employee,
        "attendance_date": start.date().isoformat(),
        "attendance_clock_in_date": start.date().isoformat(),
        "attendance_clock_in": start.strftime("%H:%M:%S"),
        "attendance_clock_out_date": end.date().isoformat() if end is not None else None,
        "attendance_clock_out": end.strftime("%H:%M:%S") if end is not None else None,
        "attendance_worked_hour": total if total is not None else f"{minutes // 60:02}:{minutes % 60:02}",
        "attendance_validated": validated,
        "approved_by": None,
        "employee_first_name": "synthetic data outside canonical staffing",
    }


class SyntheticHorilla:
    def __init__(self):
        self.rows = []
        self.requests = []
        self.status = None
        self.truncate = False
        self.ignore_employee = False
        self.after_response = None
        self.chunk_delay = 0
        self.response_delay = 0

    def handler(self):
        api = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_GET(self):
                url = urlsplit(self.path)
                params = parse_qs(url.query)
                api.requests.append((url.path, params))
                if api.status is not None:
                    self.send_response(api.status)
                    if api.status == 302:
                        self.send_header("Location", "/unexpected-redirect")
                    self.end_headers()
                    return
                if url.path != PATH or self.headers.get("Authorization") != "Bearer synthetic.jwt.token":
                    self.send_error(403)
                    return
                employee = int(params["employee"][0])
                first, last = params["attendance_date__gte"][0], params["attendance_date__lte"][0]
                records = [
                    row for row in api.rows
                    if row["attendance_validated"] and first <= row["attendance_date"] <= last
                    and (api.ignore_employee or row["employee_id"] == employee)
                ]
                next_page = "https://other.example/paged" if api.truncate else None
                payload = json.dumps({
                    "count": len(records), "results": [] if api.truncate else records,
                    "previous": None, "next": next_page,
                }).encode()
                if api.after_response is not None:
                    api.after_response(employee)
                if api.response_delay:
                    sleep(api.response_delay)
                try:
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(payload)))
                    self.end_headers()
                    if api.chunk_delay:
                        for index in range(0, len(payload), 16):
                            self.wfile.write(payload[index:index + 16])
                            sleep(api.chunk_delay)
                    else:
                        self.wfile.write(payload)
                except ConnectionError:
                    pass  # A client can close a timed-out fixture response.

        return Handler


class HorillaConformanceTest(TestCase):
    def setUp(self):
        self.api = SyntheticHorilla()
        server = ThreadingHTTPServer(("127.0.0.1", 0), self.api.handler())
        self.addCleanup(server.server_close)
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        self.url = f"http://127.0.0.1:{server.server_port}"
        self.approvals = {}
        self.adapter = self.make_adapter()
        self.check = StaffingConformance(self, "T16")
        self.demand = calculate_demand(overlapping_procedures())

    def make_adapter(self, **overrides):
        return HorillaAttendanceAdapter(self.url, **{
            "token_provider": lambda: "synthetic.jwt.token",
            "roster_series": "T16", "location": "Denver", "window": PERIOD,
            "clock_zone": DENVER_STANDARD_TIME, "attendance_history_start": at(9, 0).date() - timedelta(days=3),
            "workers": WORKERS, "approval_export_provider": self.approval_export,
            **overrides,
        })

    def approval_export(self):
        rows = []
        for (employee, ref, span), value in self.approvals.items():
            segments = [(value, span)] if isinstance(value, str) else value
            rows.append({
                "attendance_id": ref, "employee_id": employee, "approved_by": "synthetic-manager",
                "clock_in": span.starts_at.isoformat(), "clock_out": span.ends_at.isoformat(),
                "worked_segments": [
                    {
                        "location": site, "starts_at": window.starts_at.isoformat(),
                        "ends_at": window.ends_at.isoformat(),
                    }
                    for site, window in segments
                ],
            })
        return {"contract": APPROVAL_CONTRACT, "installation": self.url, "approvals": rows}

    def assignment(self, staff, window=PROCEDURE):
        worker = RUN[staff]
        return StaffingAssignment(staff, "Denver", worker.role, worker.specialty, window)

    def baseline(self):
        return StaffScheduleEvidence(RosterSnapshot(
            "scheduler/published", at(8, 30), "synthetic-scheduler", "Published",
            (self.assignment(FIRST), self.assignment(CALLOUT)),
        ), (), None, ())

    def read(self, planning):
        return self.check.observe(self.adapter.reconcile("T16", planning))

    def variance(self, evidence):
        return compare_staffing(
            self.demand, evidence.published, period=PERIOD, revisions=evidence.revisions,
            attendance=evidence.attendance,
        )

    def test_scheduler_publishes_float_and_verified_horilla_approval_leaves_two_minutes_short(self):
        summary, = summarize_demand(self.demand, PERIOD.starts_at, PERIOD.ends_at)
        self.assertEqual((summary.peak_headcount, summary.staff_minutes), (2, 20))
        baseline = self.baseline()
        self.assertIsNone(self.read(baseline).attendance)
        callout = RosterSnapshot(
            "scheduler/callout", at(8, 45), "synthetic-scheduler", "Callout", (self.assignment(FIRST),),
        )
        planning = replace(baseline, revisions=(callout,))
        request = OpenShiftRequest(uuid4().hex, "Denver", "RN", "procedure-qualified", PROCEDURE, 1)
        first_row = attendance(1, 101, at(9, 10), at(9, 20))
        float_row = attendance(2, 103, at(9, 12), at(9, 20), validated=False)
        self.api.rows.extend((first_row, float_row))
        self.approvals[101, 1, PROCEDURE] = "Denver"
        pending = self.read(planning)
        self.check.expect_open_shift(pending, request, "pending")
        gap, = self.variance(pending).revised_gaps
        self.assertEqual((gap.starts_at, gap.ends_at, gap.staff_minutes), (at(9, 10), at(9, 20), 10))

        # Horilla can set the same flag automatically. A bare validated row supplies no worked credit.
        float_row["attendance_validated"] = True
        still_pending = self.read(planning)
        self.check.expect_open_shift(still_pending, request, "pending")
        self.assertEqual([item.staff_id for item in still_pending.attendance.worked_intervals], [FIRST])
        self.assertEqual(still_pending.attendance.unresolved_exceptions, ("horilla/attendance/2",))

        replacement = self.assignment(FLOAT)
        revised = RosterSnapshot(
            "scheduler/replacement", at(8, 50), "synthetic-scheduler", "Float published",
            (self.assignment(FIRST), replacement),
        )
        confirmed = replace(
            planning, revisions=(callout, revised), coverage_links=((request.correlation_id, replacement),),
        )
        covered = self.read(confirmed)
        self.check.expect_open_shift(covered, request, "confirmed")
        self.assertEqual(covered.published, baseline.published)
        self.assertEqual(self.variance(covered).revised_gaps, ())
        self.assertEqual([item.staff_id for item in covered.attendance.worked_intervals], [FIRST])

        self.approvals[103, 2, TimeWindow(at(9, 12), at(9, 20))] = "Denver"
        actual = self.read(confirmed)
        self.assertEqual(actual.attendance.roster_reference, revised.reference)
        self.assertEqual(actual.attendance.unresolved_exceptions, ())
        gap, = self.variance(actual).approved_attendance_gaps
        self.assertEqual((gap.starts_at, gap.ends_at, gap.staff_minutes), (at(9, 10), at(9, 12), 2))
        self.assertNotIn("employee_first_name", json.dumps(actual.as_provider_message("T16")))

        float_row["attendance_clock_in"] = "09:13:00"
        float_row["attendance_worked_hour"] = "00:07"
        edited = self.read(confirmed)
        self.assertEqual([item.staff_id for item in edited.attendance.worked_intervals], [FIRST])
        self.assertIn("horilla/attendance/2", edited.attendance.unresolved_exceptions)

    def test_closed_continuous_work_and_matching_site_are_required(self):
        self.api.rows.extend((
            attendance(1, 101, at(9, 10), at(9, 20), total="00:08"),
            attendance(2, 102, at(9, 10), at(9, 20)),
            attendance(3, 103, at(9, 10), None),
        ))
        self.approvals.update({(101, 1, PROCEDURE): "Denver", (102, 2, PROCEDURE): "Aurora"})
        unknown = self.read(self.baseline()).attendance
        self.assertEqual(unknown.worked_intervals, ())
        self.assertIn("horilla/attendance/1", unknown.unresolved_exceptions)
        self.assertIn("horilla/attendance/3", unknown.unresolved_exceptions)
        self.api.rows[0]["attendance_worked_hour"] = "00:10"
        approved = self.read(self.baseline()).attendance
        self.assertEqual([assignment.staff_id for assignment in approved.worked_intervals], [FIRST])
        self.assertIn("horilla/attendance/3", approved.unresolved_exceptions)
        self.assertFalse(any(assignment.staff_id == CALLOUT for assignment in approved.worked_intervals))

        for total, segments in (("00:00", []), ("00:10", "Aurora")):
            with self.subTest(verified_total=total, worked=segments):
                self.api.rows = [attendance(1, 101, at(9, 10), at(9, 20), total=total)]
                self.approvals = {(101, 1, PROCEDURE): segments}
                reconciled = self.read(self.baseline())
                self.assertEqual(reconciled.attendance.worked_intervals, ())
                gap, = self.variance(reconciled).approved_attendance_gaps
                self.assertEqual((gap.starts_at, gap.ends_at, gap.staff_minutes), (at(9, 10), at(9, 20), 20))

    def test_complete_date_ranges_are_disjoint_and_capture_overnight_work(self):
        history_start = at(9, 0).date() - timedelta(days=101)
        self.adapter = self.make_adapter(attendance_history_start=history_start)
        starts, ends = at(23, 0) - timedelta(days=1), at(9, 15)
        row = attendance(1, 101, starts, ends)
        self.api.rows.append(row)
        self.approvals[101, 1, TimeWindow(starts, ends)] = "Denver"
        worked, = self.read(self.baseline()).attendance.worked_intervals
        self.assertEqual(worked.window, TimeWindow(at(9, 0), at(9, 15)))
        ranges = [
            (date.fromisoformat(query["attendance_date__gte"][0]),
             date.fromisoformat(query["attendance_date__lte"][0]))
            for _, query in self.api.requests if query["employee"] == ["101"]
        ]
        self.assertEqual(ranges, [
            (history_start, history_start + timedelta(days=99)),
            (history_start + timedelta(days=100), at(9, 30).date()),
        ] * 2)
        self.assertTrue(all("page" not in query and query["page_size"] == ["100"] for _, query in self.api.requests))

    def test_truncated_cross_employee_and_unavailable_reads_fail_closed(self):
        self.assertIsNone(self.read(self.baseline()).attendance)
        self.api.rows.append(attendance(2, 102, at(9, 10), at(9, 20)))
        self.api.truncate = True
        with self.assertRaisesRegex(HorillaAttendanceError, "complete attendance date range"):
            self.read(self.baseline())
        self.api.truncate = False
        self.api.ignore_employee = True
        with self.assertRaisesRegex(HorillaAttendanceError, "Unexpected identity"):
            self.read(self.baseline())
        for status in (302, 403, 429, 503):
            with self.subTest(status=status):
                self.api.status = status
                with self.assertRaisesRegex(HorillaAttendanceError, f"HTTP {status}"):
                    self.read(self.baseline())
        self.assertFalse(any(path != PATH for path, _ in self.api.requests))

    def test_approval_export_preserves_breaks_and_accepts_subminute_clock_times(self):
        starts = at(9, 10) + timedelta(seconds=17)
        ends = at(9, 20) + timedelta(seconds=47)
        span = TimeWindow(starts, ends)
        before_break = TimeWindow(starts, at(9, 14))
        after_break = TimeWindow(at(9, 16), ends)
        row = attendance(1, 101, starts, ends, total="00:10")
        self.api.rows.append(row)
        self.approvals[101, 1, span] = [("Denver", before_break), ("Denver", after_break)]

        uncertain = self.read(self.baseline()).attendance
        self.assertEqual(uncertain.worked_intervals, ())
        self.assertIn("horilla/attendance/1", uncertain.unresolved_exceptions)

        row["attendance_worked_hour"] = "00:08"
        approved = self.read(self.baseline()).attendance
        self.assertEqual([item.window for item in approved.worked_intervals], [before_break, after_break])
        self.assertNotIn("horilla/attendance/1", approved.unresolved_exceptions)

    def test_overlapping_rows_leave_other_workers_and_disjoint_segments_usable(self):
        starts = at(23, 0) - timedelta(days=1)
        early = TimeWindow(starts, at(9, 15))
        later = TimeWindow(at(9, 14), at(9, 20))
        retained = TimeWindow(at(9, 17), at(9, 20))
        self.api.rows.extend((
            attendance(1, 101, starts, at(9, 15)),
            attendance(2, 101, at(9, 14), at(9, 20), total="00:04"),
            attendance(3, 102, at(9, 10), at(9, 20)),
        ))
        self.approvals.update({
            (101, 2, later): [("Denver", TimeWindow(at(9, 14), at(9, 15))), ("Denver", retained)],
            (102, 3, PROCEDURE): "Denver",
        })
        for site, exceptions in (
            ("Denver", ("horilla/attendance/1", "horilla/attendance/2")),
            ("Aurora", ("horilla/attendance/2",)),
        ):
            with self.subTest(site=site):
                self.approvals[101, 1, early] = site
                approved = self.read(self.baseline()).attendance
                self.assertEqual([(item.staff_id, item.window) for item in approved.worked_intervals], [
                    (FIRST, retained), (CALLOUT, PROCEDURE),
                ])
                self.assertEqual(approved.unresolved_exceptions, exceptions)

    def test_same_count_correction_during_read_is_detected(self):
        row = attendance(1, 101, at(9, 10), at(9, 20))
        self.api.rows.append(row)
        self.approvals[101, 1, PROCEDURE] = "Denver"

        def correct_after_first_employee(employee):
            if employee == 101:
                row["attendance_clock_in"] = "09:11:00"
                row["attendance_worked_hour"] = "00:09"

        self.api.after_response = correct_after_first_employee
        with self.assertRaisesRegex(HorillaAttendanceError, "changed during reconciliation"):
            self.read(self.baseline())

    def test_scoped_export_and_revocation_are_checked(self):
        self.api.rows.append(attendance(1, 101, at(9, 10), at(9, 20)))
        self.approvals[101, 1, PROCEDURE] = "Denver"
        self.adapter = self.make_adapter(approval_export_provider=lambda: {
            **self.approval_export(), "installation": "https://another.example",
        })
        with self.assertRaisesRegex(HorillaAttendanceError, "out of scope"):
            self.read(self.baseline())

        self.adapter = self.make_adapter()
        self.api.after_response = lambda employee: self.approvals.clear()
        with self.assertRaisesRegex(HorillaAttendanceError, "changed during reconciliation"):
            self.read(self.baseline())

    def test_deadline_covers_slow_response_body_and_complete_feed(self):
        self.api.rows.append(attendance(1, 101, at(9, 10), at(9, 20)))
        self.api.chunk_delay = 0.04
        self.adapter = self.make_adapter(timeout=0.25)
        started = monotonic()
        with self.assertRaisesRegex(HorillaAttendanceError, "exceeded its deadline"):
            self.read(self.baseline())
        self.assertLess(monotonic() - started, 1.0)
        self.assertEqual(len(self.api.requests), 1)

        self.api.chunk_delay = 0
        self.api.response_delay = 0.11
        self.api.requests.clear()
        self.adapter = self.make_adapter(timeout=0.37)
        with self.assertRaisesRegex(HorillaAttendanceError, "exceeded its deadline|Could not reach"):
            self.read(self.baseline())
        self.assertGreaterEqual(len(self.api.requests), 2)

    def test_configuration_requires_token_source_and_previous_local_date(self):
        with self.assertRaisesRegex(ValueError, "callable Horilla token"):
            self.make_adapter(token_provider=None)
        with self.assertRaisesRegex(ValueError, "previous local date"):
            self.make_adapter(attendance_history_start=at(9, 0).date())
