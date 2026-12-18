"""T-18 conformance against BambooHR's native scheduling and time tracking shapes."""

import json
import re
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, Thread
from unittest import TestCase
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4
from zoneinfo import ZoneInfo

from open_practice.bamboohr_adapter import BambooHRAdapter, BambooHRError, BambooHRRoster, BambooHRWorker
from open_practice.staff_schedule_provider import OpenShiftRequest
from open_practice.staffing_demand import calculate_demand, summarize_demand
from open_practice.staffing_variance import TimeWindow, compare_staffing
from open_practice.tests.qa_staffing import T13_STAFFING, load_qa_run
from open_practice.tests.staff_provider_conformance import StaffingConformance
from open_practice.tests.test_staffing_demand import at, overlapping_procedures


SHIFTS = "/api/v1/scheduling/shifts"
CLAIMS = "/api/v1/scheduling/shift-claims"
TIMESHEETS = "/api/v1/time-tracking/timesheets"
CLOCK = "/api/v1/time-tracking/clock-entries"
SCHEDULE = "0199de9b-6bcb-77e7-941d-3caf74b9a372"
PERIOD = TimeWindow(at(9, 0), at(9, 30))
PROCEDURE = TimeWindow(at(9, 10), at(9, 20))
RUN = load_qa_run(T13_STAFFING)
WORKERS = {
    n: BambooHRWorker(staff, worker.role, worker.specialty)
    for n, (staff, worker) in enumerate(RUN.items(), 101)
}
FIRST, CALLOUT = (key for key, worker in WORKERS.items() if RUN[worker.staff_id].assignment == "scheduled")
FLOAT, = (key for key, worker in WORKERS.items() if RUN[worker.staff_id].assignment == "float")
DAY = at(9, 0).date()
APPROVED_AT = "2026-11-29T18:00:00Z"
CHANGED_AT = "2026-11-27T18:00:00Z"


def shift(employees, window=PROCEDURE):
    return {
        "id": str(uuid4()), "scheduleId": SCHEDULE, "status": "published", "name": "Procedure coverage",
        "start": window.starts_at.isoformat(), "end": window.ends_at.isoformat(),
        "timezone": "America/Denver", "color": "407A90", "employeeIds": list(employees),
        "claimable": False, "claimsRequireApproval": False, "unpublishedChanges": None,
    }


def timesheet(employee, status="APPROVED"):
    return {
        "id": employee + 1000, "employeeId": employee, "status": status, "type": "CLOCK",
        "startDate": "2026-11-22", "endDate": "2026-11-28", "hoursLastChangedAt": CHANGED_AT,
        "approvedAt": APPROVED_AT if status == "APPROVED" else None,
        "approvedBy": 75 if status == "APPROVED" else None,
    }


def clock(employee, shift_id, start, end):
    return {
        "id": employee + 2000, "employeeId": employee, "timesheetId": employee + 1000,
        "date": DAY.isoformat(), "start": start.isoformat(), "end": end.isoformat() if end else None,
        "timezone": "America/Denver", "updatedAt": CHANGED_AT, "schedulingShiftId": shift_id,
        "note": "outside the workforce contract", "clockInLocation": {"latitude": 0, "longitude": 0},
    }


class BambooHRFixture:
    def __init__(self):
        self.shifts = [shift([FIRST]), shift([CALLOUT])]
        self.claims, self.clock_entries, self.posts, self.requests = [], [], [], []
        self.timesheets = [timesheet(FIRST), timesheet(FLOAT, "PENDING_APPROVAL")]
        self.lose_post_response = False
        self.reject_post_once = False
        self.truncate_claims = False
        self.change_approval = False
        self.deny_clock_reads = False
        self.pause_shift_read = None

    def handler(self):
        api = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def send(self, status, payload):
                data = json.dumps(payload).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_POST(self):
                if self.path != SHIFTS or self.headers.get("Authorization") != "Bearer synthetic-bamboohr":
                    return self.send(403, {})
                if api.reject_post_once:
                    api.reject_post_once = False
                    return self.send(401, {})
                payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                api.posts.append(payload)
                result = {**payload, "id": str(uuid4())}
                api.shifts.append(result)
                return self.send(503, {}) if api.lose_post_response else self.send(201, result)

            def do_GET(self):
                if self.headers.get("Authorization") != "Bearer synthetic-bamboohr":
                    return self.send(403, {})
                target = urlsplit(self.path)
                params = {key: value[0] for key, value in parse_qs(target.query).items()}
                api.requests.append((target.path, params))
                if target.path.startswith(TIMESHEETS + "/"):
                    sheet = next(item for item in api.timesheets if item["id"] == int(target.path.rsplit("/", 1)[1]))
                    if api.change_approval:
                        sheet = {**sheet, "status": "PENDING_APPROVAL", "approvedAt": None}
                    return self.send(200, sheet)
                rows = self.collection(target.path, params)
                if rows is None:
                    return self.send(403, {})
                if target.path == SHIFTS and api.pause_shift_read is not None:
                    entered, release = api.pause_shift_read
                    api.pause_shift_read = None
                    entered.set()
                    release.wait(5)
                page, size = int(params["page"]), int(params["pageSize"])
                chunk = rows[(page - 1) * size:page * size]
                total = len(rows)
                if target.path == CLAIMS and api.truncate_claims:
                    total += 1
                return self.send(200, {"data": chunk, "meta": {
                    "page": page, "pageSize": size, "totalItems": total, "totalPages": (total + size - 1) // size,
                }})

            def collection(self, path, params):
                if path == SHIFTS:
                    return [row for row in api.shifts if row["scheduleId"] == params["scheduleIds"]
                            and row["status"] == params["statuses"]]
                if path == CLAIMS:
                    ref = re.fullmatch(r"shiftId eq '([^']+)'", params["filter"])[1]
                    return [row for row in api.claims if row["shiftId"] == ref]
                if path == TIMESHEETS:
                    employee, last, first = re.fullmatch(
                        r"employeeId eq (\d+) and startDate le ([\d-]+) and endDate ge ([\d-]+)", params["filter"],
                    ).groups()
                    return [row for row in api.timesheets if row["employeeId"] == int(employee)
                            and row["startDate"] <= last and first <= row["endDate"]]
                if path == CLOCK and not api.deny_clock_reads:
                    sheet_id, _ = re.fullmatch(r"timesheetId eq (\d+) and employeeId eq (\d+)", params["filter"]).groups()
                    return [row for row in api.clock_entries if row["timesheetId"] == int(sheet_id)]
                return None

        return Handler


class BambooHRConformanceTest(TestCase):
    def setUp(self):
        self.api = BambooHRFixture()
        history = TemporaryDirectory()
        self.addCleanup(history.cleanup)
        self.history_path = Path(history.name) / "bamboohr.sqlite"
        server = ThreadingHTTPServer(("127.0.0.1", 0), self.api.handler())
        self.addCleanup(server.server_close)
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        self.origin = f"http://127.0.0.1:{server.server_port}"
        self.adapter = self.make_adapter()
        self.check = StaffingConformance(self, "T18")
        self.request = OpenShiftRequest(uuid4().hex, "Denver", "RN", "procedure-qualified", PROCEDURE, 1)
        self.demand = calculate_demand(overlapping_procedures())

    def make_adapter(self, **options):
        return BambooHRAdapter(**{
            "token_provider": lambda: "synthetic-bamboohr", "origin": self.origin,
            "roster": BambooHRRoster("T18", SCHEDULE, "Denver", PERIOD, ZoneInfo("America/Denver")),
            "workers": WORKERS, "history_path": self.history_path, **options,
        })

    def read(self):
        return self.check.read(self.adapter)

    def variance(self, evidence):
        return compare_staffing(
            self.demand, evidence.published, period=PERIOD,
            revisions=evidence.revisions, attendance=evidence.attendance,
        )

    def callout_and_post(self):
        first = self.api.shifts[0]["id"]
        self.api.clock_entries.append(clock(FIRST, first, at(9, 10), at(9, 20)))
        baseline = self.read()
        self.api.shifts.pop()
        self.adapter.post_open_shift(self.request)
        open_shift = self.api.shifts[-1]
        self.api.claims.append({"id": str(uuid4()), "shiftId": open_shift["id"], "employeeId": FLOAT,
                                "status": "pending"})
        self.api.clock_entries.append(clock(FLOAT, open_shift["id"], at(9, 12), at(9, 20)))
        return baseline, open_shift

    def test_pending_claim_and_unpublished_assignment_then_approved_late_arrival(self):
        summary, = summarize_demand(self.demand, PERIOD.starts_at, PERIOD.ends_at)
        self.assertEqual((summary.peak_headcount, summary.staff_minutes), (2, 20))
        baseline, open_shift = self.callout_and_post()
        self.assertEqual({row.staff_id for row in baseline.published.assignments}, {"RN-01", "RN-02"})
        self.assertEqual(self.api.posts[0], {
            "scheduleId": SCHEDULE, "name": f"openPractice {self.request.correlation_id}", "status": "published",
            "color": "407A90", "timezone": "America/Denver", "capacity": 1, "claimable": True,
            "claimsRequireApproval": True, "employeeIds": [],
            "start": "2026-11-26T16:10:00Z", "end": "2026-11-26T16:20:00Z",
        })
        self.api.shifts.append({**shift([FLOAT]), "scheduleId": str(uuid4())})
        for status in ("pending", "approved"):
            self.api.claims[0]["status"] = status
            open_shift["unpublishedChanges"] = {"employeeIds": [FLOAT]}
            pending = self.read()
            self.check.expect_open_shift(pending, self.request, "pending")
            gap, = self.variance(pending).revised_gaps
            self.assertEqual((gap.starts_at, gap.ends_at, gap.staff_minutes), (at(9, 10), at(9, 20), 10))

        open_shift["employeeIds"] = [FLOAT]
        self.adapter = self.make_adapter()
        covered = self.read()
        self.check.expect_open_shift(covered, self.request, "confirmed")
        self.assertEqual(covered.published, baseline.published)
        self.assertEqual(self.variance(covered).revised_gaps, ())
        self.assertEqual([row.staff_id for row in covered.attendance.worked_intervals], ["RN-01"])

        self.api.timesheets[1] = timesheet(FLOAT)
        evidence = self.read()
        gap, = self.variance(evidence).approved_attendance_gaps
        self.assertEqual((gap.starts_at, gap.ends_at, gap.staff_minutes), (at(9, 10), at(9, 12), 2))
        self.assertEqual(evidence.attendance.unresolved_exceptions, ())
        self.assertNotIn("clockInLocation", json.dumps(evidence.as_provider_message("T18")))

    def test_published_float_waits_for_claim_and_loses_coverage_on_withdrawal(self):
        baseline, open_shift = self.callout_and_post()
        called_out = self.read()
        open_shift["employeeIds"] = [FLOAT]
        pending = self.read()
        self.check.expect_open_shift(pending, self.request, "pending")
        self.assertEqual(self.variance(pending).revised_gaps, self.variance(called_out).revised_gaps)
        self.assertEqual(pending.current, called_out.current)
        self.assertEqual(pending.coverage_links, ())

        self.api.claims[0]["status"] = "approved"
        self.adapter = self.make_adapter()
        approved = self.read()
        self.check.expect_open_shift(approved, self.request, "confirmed")
        self.assertEqual(self.variance(approved).revised_gaps, ())
        self.api.timesheets[1] = timesheet(FLOAT)
        worked = self.read()
        gap, = self.variance(worked).approved_attendance_gaps
        self.assertEqual((gap.starts_at, gap.ends_at, gap.staff_minutes), (at(9, 10), at(9, 12), 2))

        self.api.claims.clear()
        withdrawn = self.read()
        self.check.expect_open_shift(withdrawn, self.request, "pending")
        gap, = self.variance(withdrawn).revised_gaps
        self.assertEqual((gap.starts_at, gap.ends_at, gap.staff_minutes), (at(9, 10), at(9, 20), 10))
        self.assertEqual(withdrawn.published, baseline.published)
        self.assertEqual(withdrawn.attendance.worked_intervals, worked.attendance.worked_intervals)
        self.assertEqual(withdrawn.revisions[:-1], worked.revisions)
        self.assertEqual(self.read().revisions, withdrawn.revisions)

    def test_pending_published_shift_preserves_approved_work_after_removal(self):
        _, open_shift = self.callout_and_post()
        open_shift["employeeIds"] = [FLOAT]
        self.api.timesheets[1] = timesheet(FLOAT)
        pending = self.read()
        self.assertEqual(self.variance(pending).approved_attendance_gaps[0].staff_minutes, 2)
        self.assertEqual([g.staff_minutes for g in self.variance(pending).revised_gaps], [10])
        self.api.shifts.remove(open_shift)
        self.adapter = self.make_adapter()
        self.assertEqual(self.read().attendance.worked_intervals, pending.attendance.worked_intervals)

    def test_recovering_a_lost_post_cannot_count_a_pending_assignment(self):
        self.read()
        self.api.shifts.pop()
        self.api.lose_post_response = True
        with self.assertRaisesRegex(BambooHRError, "HTTP 503"):
            self.adapter.post_open_shift(self.request)
        open_shift = self.api.shifts[-1]
        open_shift["employeeIds"] = [FLOAT]
        pending = self.read()
        self.check.expect_open_shift(pending, self.request, "pending")
        self.assertEqual([g.staff_minutes for g in self.variance(pending).revised_gaps], [10])
        self.adapter = self.make_adapter()
        self.adapter.post_open_shift(self.request)
        self.assertEqual(self.read().revisions, pending.revisions)
        self.assertEqual(len(self.api.posts), 1)

    def test_mixed_claims_count_only_the_approved_employee_for_each_slot(self):
        baseline = self.read()
        self.api.shifts.clear()
        request = replace(self.request, headcount=2)
        self.adapter.post_open_shift(request)
        opened = self.api.shifts[-1]
        opened["employeeIds"] = [FIRST, FLOAT]
        self.api.claims.extend([
            {"id": str(uuid4()), "shiftId": opened["id"], "employeeId": FIRST, "status": "approved"},
            {"id": str(uuid4()), "shiftId": opened["id"], "employeeId": FLOAT, "status": "pending"},
        ])
        partial = self.read()
        self.check.expect_open_shift(partial, request, "pending")
        self.assertEqual([row.staff_id for row in partial.current.assignments], ["RN-01"])
        self.assertEqual([g.staff_minutes for g in self.variance(partial).revised_gaps], [10])
        self.api.claims[-1]["status"] = "approved"
        full = self.read()
        self.check.expect_open_shift(full, request, "confirmed")
        self.assertEqual(self.variance(full).revised_gaps, ())
        self.assertEqual(full.published, baseline.published)

    def test_shorter_published_shift_does_not_partially_confirm_the_request(self):
        _, open_shift = self.callout_and_post()
        open_shift["employeeIds"] = [FLOAT]
        open_shift["start"] = at(9, 12).isoformat()
        self.api.claims[0]["status"] = "approved"
        pending = self.read()
        self.check.expect_open_shift(pending, self.request, "pending")
        self.assertEqual([g.staff_minutes for g in self.variance(pending).revised_gaps], [10])

    def test_approved_claim_for_unqualified_float_keeps_coverage_pending(self):
        self.adapter = self.make_adapter(
            history_path=self.history_path.with_name("unqualified.sqlite"),
            workers={**WORKERS, FLOAT: replace(WORKERS[FLOAT], qualification="general")},
        )
        _, open_shift = self.callout_and_post()
        self.api.claims[0]["status"] = "approved"
        open_shift["employeeIds"] = [FLOAT]
        evidence = self.read()
        self.check.expect_open_shift(evidence, self.request, "pending")
        self.assertEqual(evidence.coverage_links, ())
        self.assertEqual(self.variance(evidence).revised_gaps[0].staff_minutes, 10)

    def test_lost_create_response_is_recovered_without_a_second_post(self):
        self.read()
        self.api.lose_post_response = True
        with self.assertRaisesRegex(BambooHRError, "HTTP 503"):
            self.adapter.post_open_shift(self.request)
        restarted = self.make_adapter()
        restarted.post_open_shift(self.request)
        restarted.post_open_shift(self.request)
        self.assertEqual(len(self.api.posts), 1)
        self.check.expect_open_shift(self.read(), self.request, "pending")
        with self.assertRaisesRegex(BambooHRError, "different requirements"):
            restarted.post_open_shift(replace(self.request, headcount=2))

    def test_rejected_create_can_be_retried_after_renewing_authorization(self):
        self.read()
        self.api.reject_post_once = True
        with self.assertRaisesRegex(BambooHRError, "HTTP 401"):
            self.adapter.post_open_shift(self.request)
        self.adapter.post_open_shift(self.request)
        self.adapter.post_open_shift(self.request)
        self.assertEqual(len(self.api.posts), 1)
        self.check.expect_open_shift(self.read(), self.request, "pending")

    def test_reads_later_pages_before_freezing_the_published_roster(self):
        self.api.shifts[0:0] = [shift([]) for _ in range(100)]
        evidence = self.read()
        self.assertEqual({row.staff_id for row in evidence.published.assignments}, {"RN-01", "RN-02"})
        shift_reads = [params for path, params in self.api.requests if path == SHIFTS]
        self.assertEqual([params["page"] for params in shift_reads], ["1", "2"])

    def test_approved_clock_entry_needs_a_persisted_recurring_shift(self):
        first_shift = self.api.shifts[0]
        series_id = first_shift["id"]
        first_shift["id"] = f"{series_id}_20261126T091000"
        later_shift = shift([FIRST], TimeWindow(at(9, 20), at(9, 30)))
        later_shift["id"] = f"{series_id}_20261126T092000"
        self.api.shifts.append(later_shift)

        clock_in, clock_out = at(9, 12), at(9, 20)
        self.api.clock_entries.append(clock(FIRST, first_shift["id"], clock_in, clock_out))
        virtual = self.read()
        self.assertTrue(any(row.staff_id == WORKERS[FIRST].staff_id for row in virtual.published.assignments))
        self.assertEqual(virtual.attendance.worked_intervals, ())
        self.assertIn(f"bamboohr/clock/{FIRST + 2000}", virtual.attendance.unresolved_exceptions)

        occurrence = shift([FIRST])
        self.api.shifts[0] = occurrence
        self.api.clock_entries[:] = [
            clock(FIRST, occurrence["id"], clock_in, clock_out),
            {**clock(FIRST, later_shift["id"], at(9, 22), at(9, 24)), "id": 9001},
        ]
        attendance = self.read().attendance
        worked, = attendance.worked_intervals
        self.assertEqual((worked.staff_id, worked.location, worked.window),
                         (WORKERS[FIRST].staff_id, "Denver", TimeWindow(clock_in, clock_out)))
        self.assertNotIn(f"bamboohr/clock/{FIRST + 2000}", attendance.unresolved_exceptions)
        self.assertIn("bamboohr/clock/9001", attendance.unresolved_exceptions)

    def test_retains_approved_work_after_schedule_removal_and_checks_edits(self):
        _, open_shift = self.callout_and_post()
        open_shift["employeeIds"] = [FLOAT]
        self.api.claims[0]["status"] = "approved"
        self.api.timesheets[1] = timesheet(FLOAT)
        approved = self.read()
        self.api.shifts.remove(open_shift)
        revised = self.read()
        self.check.expect_open_shift(revised, self.request, "pending")
        self.assertEqual(revised.attendance.worked_intervals, approved.attendance.worked_intervals)
        self.api.timesheets[1]["hoursLastChangedAt"] = "2026-11-30T18:00:00Z"
        self.assertEqual([row.staff_id for row in self.read().attendance.worked_intervals], ["RN-01"])

    def test_open_unlinked_and_overlapping_clock_entries_do_not_cover_work(self):
        _, open_shift = self.callout_and_post()
        open_shift["employeeIds"] = [FLOAT]
        self.api.timesheets[1] = timesheet(FLOAT)
        good = self.api.clock_entries[-1]
        open_entry = {**clock(FLOAT, open_shift["id"], at(9, 20), None), "id": 9001}
        outside_site = {**clock(FLOAT, str(uuid4()), at(9, 15), at(9, 18)), "id": 9002}
        self.api.clock_entries.extend([open_entry, outside_site])
        evidence = self.read()
        self.assertEqual([row.staff_id for row in evidence.attendance.worked_intervals], ["RN-01"])
        self.assertTrue({f"bamboohr/clock/{ref}" for ref in (9001, 9002, good["id"])}
                        .issubset(evidence.attendance.unresolved_exceptions))
        self.api.clock_entries[-1] = {**outside_site, "start": at(9, 20).isoformat(),
                                      "end": at(9, 24).isoformat(), "schedulingShiftId": None}
        self.assertEqual({row.staff_id for row in self.read().attendance.worked_intervals}, {"RN-01", "RN-03"})

    def test_incomplete_collections_or_revoked_approval_leave_history_unchanged(self):
        baseline, open_shift = self.callout_and_post()
        self.api.truncate_claims = True
        with self.assertRaisesRegex(BambooHRError, "incomplete"):
            self.adapter.get_staffing("T18")
        self.api.truncate_claims = False
        self.api.change_approval = True
        with self.assertRaisesRegex(BambooHRError, "approval changed"):
            self.adapter.get_staffing("T18")
        self.api.change_approval = False
        self.api.deny_clock_reads = True
        with self.assertRaisesRegex(BambooHRError, "HTTP 403"):
            self.adapter.get_staffing("T18")
        self.api.deny_clock_reads = False
        open_shift["employeeIds"] = [FLOAT]
        self.api.claims[0]["status"] = "approved"
        recovered = self.read()
        self.assertEqual(recovered.published, baseline.published)
        self.assertEqual(len(recovered.revisions), 1)


    def test_slow_read_does_not_hold_writer_or_append_a_stale_roster(self):
        baseline = self.read()
        entered, release = Event(), Event()
        self.api.pause_shift_read = (entered, release)
        with ThreadPoolExecutor(max_workers=1) as executor:
            stale = executor.submit(self.adapter.get_staffing, "T18")
            try:
                self.assertTrue(entered.wait(2))
                self.api.shifts.pop()
                self.adapter = self.make_adapter()
                current = self.read()
                self.assertEqual(current.published, baseline.published)
                self.assertEqual({item.staff_id for item in current.current.assignments}, {"RN-01"})
            finally:
                release.set()
            with self.assertRaisesRegex(BambooHRError, "newer BambooHR staffing read"):
                stale.result(2)
        self.assertEqual(self.read().revisions, current.revisions)
