"""T-15 conformance against the OrangeHRM Starter v5.9.1 attendance wire format."""

import json
from dataclasses import replace
from datetime import timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
from time import monotonic, sleep
from unittest import TestCase
from unittest.mock import patch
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
        self.response_limit = None
        self.delay = 0
        self.chunk_delay = 0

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
                offset = int(query.get("offset", ["0"])[0])
                limit = int(query["limit"][0])
                if api.response_limit is not None:
                    limit = min(limit, api.response_limit)
                payload = json.dumps({
                    "data": rows[offset:offset + limit], "meta": {"total": len(rows)},
                }).encode()
                if api.delay:
                    sleep(api.delay)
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
                except (ConnectionError, TimeoutError):
                    pass  # The adapter can close a timed-out test response.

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
            "punch_in_history_start": HISTORY_START,
            # These fixture employees are staff of a dedicated synthetic clinic.
            "site_for_punch": lambda employee, record_id, direction, instant: "Denver",
            **overrides,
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

    def test_single_collection_avoids_offset_paging_and_rejects_truncation(self):
        self.api.rows[101] = [
            attendance_record(index, at(9, 10) - timedelta(days=index - 1))
            for index in range(1, 53)
        ]
        self.assertEqual(len(self.read_clock()), 1)
        requests = [query for path, query in self.api.requests if path == f"{ROUTE}/101/records"]
        self.assertEqual(len(requests), 1)
        self.assertNotIn("offset", requests[0])
        self.assertGreater(int(requests[0]["limit"][0]), 52)

        self.api.requests.clear()
        self.api.response_limit = 50
        with self.assertRaisesRegex(OrangeHRMAttendanceError, "complete bounded attendance collection"):
            self.read_clock()
        self.assertEqual(len(self.api.requests), 1)
        self.assertNotIn("offset", self.api.requests[0][1])

    def test_duplicate_record_ids_fail_the_collection(self):
        duplicate = attendance_record(1, at(9, 10))
        self.api.rows[101].extend((duplicate, duplicate))
        with self.assertRaisesRegex(OrangeHRMAttendanceError, "duplicate attendance record ID"):
            self.read_clock()

    def test_numeric_integer_and_fractional_offsets_are_normalized(self):
        offset = timezone(timedelta(hours=5, minutes=45))
        departure = at(9, 20).astimezone(offset)
        row = attendance_record(1, at(9, 12), departure)
        row["punchIn"]["offset"] = -7
        row["punchOut"]["offset"] = 5.75
        self.api.rows[101].append(row)
        self.assertEqual([event["at"] for event in self.read_clock()], [
            at(9, 12).astimezone(timezone.utc).isoformat(),
            at(9, 20).astimezone(timezone.utc).isoformat(),
        ])

    def test_each_punch_requires_matching_site_evidence(self):
        self.api.rows[101].extend((
            attendance_record(1, at(9, 10), at(9, 13)),
            attendance_record(2, at(9, 14), at(9, 20)),
        ))
        sites = {(101, 1, "in"): "Denver", (101, 1, "out"): "Aurora", (101, 2, "out"): "Denver"}
        checked = []

        def site_for_punch(employee, record_id, direction, instant):
            checked.append((employee, record_id, direction, instant))
            return sites.get((employee, record_id, direction))

        self.adapter = self.make_adapter(site_for_punch=site_for_punch)
        self.assertEqual([event["reference"] for event in self.read_clock()], [
            "orangehrm/starter-qa/record/1/in", "orangehrm/starter-qa/record/2/out",
        ])
        self.assertCountEqual(checked, [
            (101, 1, "in", at(9, 10)), (101, 1, "out", at(9, 13)),
            (101, 2, "in", at(9, 14)), (101, 2, "out", at(9, 20)),
        ])
        with self.assertRaisesRegex(ValueError, "trusted source"):
            self.make_adapter(site_for_punch=None)

    def test_body_size_is_checked_before_parsing(self):
        self.api.rows[101].append(attendance_record(1, at(9, 10)))
        with patch("open_practice.orangehrm_adapter._RESPONSE_LIMIT", 96), patch(
            "open_practice.orangehrm_adapter.json.loads",
        ) as parse:
            with self.assertRaisesRegex(OrangeHRMAttendanceError, "response exceeded the size limit"):
                self.read_clock()
            parse.assert_not_called()

    def test_deadline_covers_a_slow_stream(self):
        self.api.rows[101].append(attendance_record(1, at(9, 10)))
        self.api.rows[101][0]["punchIn"]["note"] = "synthetic" * 128
        self.api.chunk_delay = 0.04
        self.adapter = self.make_adapter(timeout=0.30)
        started = monotonic()
        with self.assertRaisesRegex(OrangeHRMAttendanceError, "exceeded its deadline"):
            self.read_clock()
        self.assertLess(monotonic() - started, 1.0)
        self.assertEqual(len(self.api.requests), 1)

    def test_deadline_is_shared_across_employees(self):
        self.api.delay = 0.18
        self.adapter = self.make_adapter(timeout=0.40)
        with self.assertRaisesRegex(OrangeHRMAttendanceError, "exceeded its deadline|Could not reach"):
            self.read_clock()
        self.assertGreaterEqual(len(self.api.requests), 2)

    def test_disabled_or_unbounded_timeouts_are_rejected(self):
        for timeout in (None, True, 0, -1, float("inf"), float("nan")):
            with self.subTest(timeout=timeout):
                with self.assertRaisesRegex(ValueError, "finite positive"):
                    self.make_adapter(timeout=timeout)

    def test_malformed_or_reversed_punches_fail_the_feed(self):
        row = attendance_record(1, at(9, 10), at(9, 20))
        self.api.rows[101].append(row)
        for offset in (None, True, 14.01, 1.2345):
            with self.subTest(offset=offset):
                row["punchOut"]["offset"] = offset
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
