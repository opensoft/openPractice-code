"""T-15 conformance against the OrangeHRM Starter v5.9.1 attendance wire format."""

import json
from dataclasses import replace
from datetime import timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
from unittest import TestCase
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

from open_practice.orangehrm_adapter import OrangeHRMAttendanceAdapter, OrangeHRMAttendanceError
from open_practice.staff_schedule_provider import OpenShiftRequest, StaffScheduleEvidence
from open_practice.staffing_demand import calculate_demand, summarize_demand
from open_practice.staffing_variance import (
    ApprovedAttendance, RosterSnapshot, StaffingAssignment, TimeWindow, compare_staffing,
)
from open_practice.tests.qa_staffing import T13_STAFFING, load_qa_run
from open_practice.tests.staff_provider_conformance import StaffingConformance, validate_provider_message
from open_practice.tests.test_staffing_demand import at, overlapping_procedures


PERIOD = TimeWindow(at(9, 0), at(9, 30))
PROCEDURE = TimeWindow(at(9, 10), at(9, 20))
RUN = load_qa_run(T13_STAFFING)
FIRST, CALLOUT = (staff_id for staff_id, worker in RUN.items() if worker.assignment == "scheduled")
FLOAT, = (staff_id for staff_id, worker in RUN.items() if worker.assignment == "float")
EMPLOYEES = dict(zip((101, 102, 103), (FIRST, CALLOUT, FLOAT), strict=True))
HISTORY_START = PERIOD.starts_at.date() - timedelta(days=60)
ROUTE = "/web/index.php/api/v2/attendance/employees"


def punch(instant):
    if instant is None:
        return dict.fromkeys(("userDate", "userTime", "offset", "note"))
    return {
        "userDate": instant.date().isoformat(),
        "userTime": instant.strftime("%H:%M"),
        "offset": format(instant.utcoffset().total_seconds() / 3600, "g"),
        "note": "synthetic private punch note",
    }


def attendance_record(record_id, start, end=None):
    return {
        "id": record_id, "punchIn": punch(start), "punchOut": punch(end),
        "duration": "0.00" if end is None else f"{(end - start).total_seconds() / 3600:.2f}",
    }


class SyntheticOrangeHRM:
    def __init__(self):
        self.rows = {employee: [] for employee in EMPLOYEES}
        self.requests = []
        self.failure = None
        self.repeat_page = False
        self.change_total = False

    def handler(self):
        api = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_GET(self):
                target = urlsplit(self.path)
                query = parse_qs(target.query)
                api.requests.append((target.path, query))
                if api.failure:
                    self.send_response(api.failure)
                    if api.failure == 302:
                        self.send_header("Location", "/redirect-target")
                    self.end_headers()
                    return
                for employee, records in api.rows.items():
                    if target.path == f"{ROUTE}/{employee}/records":
                        break
                else:
                    self.send_error(404)
                    return
                if self.headers.get("Authorization") != "Bearer synthetic-oauth-token":
                    self.send_error(401)
                    return
                start, end = query["fromDate"][0], query["toDate"][0]
                rows = [row for row in records if start <= row["punchIn"]["userDate"] <= end]
                rows.sort(key=lambda row: (row["punchIn"]["userDate"], row["punchIn"]["userTime"]), reverse=True)
                offset, limit = int(query["offset"][0]), int(query["limit"][0])
                total = len(rows) - int(api.change_total and offset > 0)
                first = 0 if api.repeat_page else offset
                size = min(limit, total - offset)
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(json.dumps({"data": rows[first:first + size], "meta": {"total": total}}).encode())

        return Handler


class OrangeHRMConformanceTest(TestCase):
    def setUp(self):
        self.api = SyntheticOrangeHRM()
        server = ThreadingHTTPServer(("127.0.0.1", 0), self.api.handler())
        self.addCleanup(server.server_close)
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        self.origin = f"http://127.0.0.1:{server.server_port}/web/index.php"
        self.adapter = self.make_adapter()
        self.check = StaffingConformance(self, "T15")

    def make_adapter(self, *, token_provider=lambda: "synthetic-oauth-token", **overrides):
        return OrangeHRMAttendanceAdapter(self.origin, token_provider, **{
            "source_id": "starter-qa", "location": "Denver", "workers": EMPLOYEES,
            "punch_in_history_start": HISTORY_START, **overrides,
        })

    def read_clock(self, window=PERIOD):
        message = self.adapter.get_clock_events(window)
        validate_provider_message(self.check.validator, message)
        return message["data"]["records"]

    def test_raw_0912_punch_is_independent_of_float_publication_and_approval(self):
        demand = calculate_demand(overlapping_procedures())
        summary, = summarize_demand(demand, PERIOD.starts_at, PERIOD.ends_at)
        self.assertEqual((summary.peak_headcount, summary.staff_minutes), (2, 20))

        def assignment(staff_id, window=PROCEDURE):
            worker = RUN[staff_id]
            return StaffingAssignment(staff_id, "Denver", worker.role, worker.specialty, window)

        def variance(evidence):
            return compare_staffing(
                demand, evidence.published, period=PERIOD, revisions=evidence.revisions,
                attendance=evidence.attendance,
            )

        published = RosterSnapshot(
            "synthetic-scheduler/published", at(8, 30), "scheduler", "Published",
            (assignment(FIRST), assignment(CALLOUT)),
        )
        baseline = self.check.observe(StaffScheduleEvidence(published, (), None, ()))
        callout = RosterSnapshot(
            "synthetic-scheduler/callout", at(8, 45), "scheduler", "Callout", (assignment(FIRST),),
        )
        pending = self.check.observe(replace(baseline, revisions=(callout,)))
        request = OpenShiftRequest(uuid4().hex, "Denver", "RN", "procedure-qualified", PROCEDURE, 1)
        self.check.expect_open_shift(pending, request, "pending")
        gap, = variance(pending).revised_gaps
        self.assertEqual((gap.starts_at, gap.ends_at, gap.headcount, gap.staff_minutes),
                         (at(9, 10), at(9, 20), 1, 10))

        self.api.rows[101].append(attendance_record(1, at(9, 10), at(9, 20)))
        self.api.rows[103].append(attendance_record(2, at(9, 12), at(9, 20)))
        clock = self.read_clock()
        self.assertEqual(
            [(row["staff_id"], row["direction"], row["at"]) for row in clock],
            [
                (FIRST, "in", at(9, 10).astimezone(timezone.utc).isoformat()),
                (FLOAT, "in", at(9, 12).astimezone(timezone.utc).isoformat()),
                (FIRST, "out", at(9, 20).astimezone(timezone.utc).isoformat()),
                (FLOAT, "out", at(9, 20).astimezone(timezone.utc).isoformat()),
            ],
        )
        self.check.expect_open_shift(pending, request, "pending")
        self.assertIsNone(variance(pending).approved_attendance_gaps)
        self.assertNotIn("synthetic private", json.dumps(clock))

        float_assignment = assignment(FLOAT)
        replacement = RosterSnapshot(
            "synthetic-scheduler/replacement", at(8, 50), "scheduler", "Float published",
            (assignment(FIRST), float_assignment),
        )
        covered = self.check.observe(replace(
            pending, revisions=(callout, replacement), coverage_links=((request.correlation_id, float_assignment),),
        ))
        self.check.expect_open_shift(covered, request, "confirmed")
        self.assertEqual(covered.published, published)
        self.assertEqual(variance(covered).revised_gaps, ())
        self.assertIsNone(variance(covered).approved_attendance_gaps)

        # This independent manager readback is deliberately separate from the OrangeHRM fixture.
        approved = ApprovedAttendance(replacement.reference, (
            assignment(FIRST), assignment(FLOAT, TimeWindow(at(9, 12), at(9, 20))),
        ))
        actual = self.check.observe(replace(covered, attendance=approved))
        gap, = variance(actual).approved_attendance_gaps
        self.assertEqual((gap.starts_at, gap.ends_at, gap.headcount, gap.staff_minutes),
                         (at(9, 10), at(9, 12), 1, 2))

    def test_overnight_fractional_offsets_and_half_open_window(self):
        offset = timezone(timedelta(hours=5, minutes=45))
        start = PERIOD.starts_at.astimezone(offset)
        end = PERIOD.ends_at.astimezone(offset)
        self.api.rows[101] = [
            attendance_record(7, start - timedelta(days=2), start),
            attendance_record(8, end),  # End-boundary event belongs to the next window.
        ]
        self.api.rows[103] = [attendance_record(9, start + timedelta(minutes=12))]
        records = self.read_clock()
        self.assertEqual(
            [(row["reference"], row["at"]) for row in records],
            [
                ("orangehrm/starter-qa/record/7/out", PERIOD.starts_at.isoformat()),
                ("orangehrm/starter-qa/record/9/in", (PERIOD.starts_at + timedelta(minutes=12)).isoformat()),
            ],
        )

    def test_pagination_requires_unique_stable_complete_pages(self):
        self.api.rows[101] = [
            attendance_record(index, at(9, 10) - timedelta(days=index - 1))
            for index in range(1, 53)
        ]
        self.assertEqual(len(self.read_clock()), 1)
        offsets = [query["offset"] for path, query in self.api.requests if path == f"{ROUTE}/101/records"]
        self.assertEqual(offsets, [["0"], ["50"]])
        self.api.repeat_page = True
        with self.assertRaisesRegex(OrangeHRMAttendanceError, "duplicate attendance record ID"):
            self.read_clock()
        self.api.repeat_page = False
        self.api.change_total = True
        with self.assertRaisesRegex(OrangeHRMAttendanceError, "changed during the read"):
            self.read_clock()

    def test_malformed_or_reversed_punches_fail_the_feed(self):
        row = attendance_record(1, at(9, 10), at(9, 20))
        self.api.rows[101].append(row)
        row["punchOut"]["offset"] = None
        with self.assertRaisesRegex(OrangeHRMAttendanceError, "invalid punch timestamp"):
            self.read_clock()
        row["punchOut"] = punch(at(9, 9))
        with self.assertRaisesRegex(OrangeHRMAttendanceError, "punch-out before punch-in"):
            self.read_clock()

    def test_empty_unavailable_and_missing_tokens_are_distinct(self):
        self.assertEqual(self.read_clock(), [])
        self.assertEqual({path for path, _ in self.api.requests}, {
            f"{ROUTE}/{employee}/records" for employee in EMPLOYEES
        })
        for status in (302, 403, 429, 503):
            with self.subTest(status=status):
                self.api.failure = status
                with self.assertRaisesRegex(OrangeHRMAttendanceError, f"HTTP {status}"):
                    self.read_clock()
        self.assertFalse(any(path == "/redirect-target" for path, _ in self.api.requests))
        request_count = len(self.api.requests)
        self.adapter = self.make_adapter(token_provider=lambda: "")
        with self.assertRaisesRegex(OrangeHRMAttendanceError, "access token is unavailable"):
            self.read_clock()
        self.assertEqual(len(self.api.requests), request_count)
