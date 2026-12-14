"""T-19 conformance through the Odoo 19 JSON-2 attendance interface."""

import json
from dataclasses import replace
from datetime import timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
from unittest import TestCase
from unittest.mock import patch
from uuid import uuid4

from open_practice.odoo_adapter import APPROVAL_CONTRACT, OdooAttendanceAdapter, OdooAttendanceError, OdooWorker
from open_practice.staff_schedule_provider import OpenShiftRequest, StaffScheduleEvidence
from open_practice.staffing_demand import calculate_demand, summarize_demand
from open_practice.staffing_variance import RosterSnapshot, StaffingAssignment, TimeWindow, compare_staffing
from open_practice.tests.qa_staffing import T13_STAFFING, load_qa_run
from open_practice.tests.staff_provider_conformance import StaffingConformance
from open_practice.tests.test_staffing_demand import at, overlapping_procedures


EMPLOYEE_PATH = "/json/2/hr.employee/search_read"
ATTENDANCE_PATH = "/json/2/hr.attendance/search_read"
COMPANY = 42
DATABASE = "openpractice_qa"
SITE = "Denver"
PERIOD = TimeWindow(at(9, 0), at(9, 30))
PROCEDURE = TimeWindow(at(9, 10), at(9, 20))
RUN = load_qa_run(T13_STAFFING)
WORKERS = {
    n: OdooWorker(staff, worker.role, worker.specialty)
    for n, (staff, worker) in enumerate(RUN.items(), 101)
}
FIRST, CALLOUT = (key for key, worker in WORKERS.items() if RUN[worker.staff_id].assignment == "scheduled")
FLOAT, = (key for key, worker in WORKERS.items() if RUN[worker.staff_id].assignment == "float")
VERSION = "2026-11-26 18:00:00"


def odoo_time(instant):
    return instant.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def clock(ref, employee, start, end, **changes):
    return {
        "id": ref, "employee_id": employee, "write_date": VERSION,
        "check_in": odoo_time(start), "check_out": odoo_time(end) if end else False,
        "worked_hours": (end - start).total_seconds() / 3600 if end else 0.0,
        "in_mode": "kiosk", "out_mode": "kiosk" if end else False,
        "overtime_status": "approved", "in_location": "should stay out of provider evidence",
        **changes,
    }


def segment(start, end, site=SITE):
    return {"location": site, "starts_at": start.isoformat(), "ends_at": end.isoformat()}


def signoff(row, *segments):
    return {
        "attendance_id": row["id"], "employee_id": row["employee_id"], "write_date": row["write_date"],
        "clock_in": row["check_in"].replace(" ", "T") + "+00:00",
        "clock_out": row["check_out"].replace(" ", "T") + "+00:00",
        "approved_by": "synthetic-hr-manager", "worked_segments": list(segments),
    }


class SyntheticOdoo:
    def __init__(self):
        self.rows = []
        self.company_ids = dict.fromkeys(WORKERS, COMPANY)
        self.requests = []
        self.http_status = 200
        self.unscoped = False
        self.revise_clock = False

    def handler(self):
        api = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def respond(self, status, data):
                body = json.dumps(data).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_POST(self):
                # Read the full request before replying, even when the synthetic API rejects it.
                body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
                if (self.headers.get("Authorization") != "Bearer synthetic-odoo-key"
                        or self.headers.get("X-Odoo-Database") != DATABASE):
                    return self.respond(401, {})
                if api.http_status != 200:
                    return self.respond(api.http_status, {"name": "synthetic failure"})
                query = json.loads(body)
                api.requests.append((self.path, query))
                if (query["context"] != {"allowed_company_ids": [COMPANY], "active_test": False}
                        or query["load"] is not None or query["order"] != "id ASC"):
                    return self.respond(422, {})
                if self.path == EMPLOYEE_PATH:
                    domain = query["domain"]
                    if domain[0][:2] != ["id", "in"] or domain[1] != ["company_id", "=", COMPANY]:
                        return self.respond(422, {})
                    rows = [{"id": key, "company_id": company} for key, company in api.company_ids.items()
                            if key in domain[0][2] and company == COMPANY]
                elif self.path == ATTENDANCE_PATH:
                    domain = query["domain"]
                    if (domain[0][:2] != ["employee_id", "in"]
                            or domain[1] != ["employee_id.company_id", "=", COMPANY]
                            or domain[2][:2] != ["check_in", "<="] or domain[3] != "|"
                            or domain[4][:2] != ["check_out", ">"] or domain[5] != ["check_out", "=", False]):
                        return self.respond(422, {})
                    rows = [row for row in api.rows if api.unscoped or (
                        row["employee_id"] in domain[0][2] and api.company_ids[row["employee_id"]] == COMPANY
                        and row["check_in"] <= domain[2][2] and (
                            row["check_out"] is False or row["check_out"] > domain[4][2]
                        )
                    )]
                else:
                    return self.respond(404, {})
                fields = query["fields"]
                rows = [{key: row[key] for key in fields} for row in sorted(rows, key=lambda row: row["id"])]
                if self.path == ATTENDANCE_PATH and api.revise_clock:
                    api.rows[0]["write_date"] = "2026-11-26 18:00:01"
                self.respond(200, rows[:query["limit"]])

        return Handler


class OdooConformanceTest(TestCase):
    def setUp(self):
        self.api = SyntheticOdoo()
        self.approvals = []
        server = ThreadingHTTPServer(("127.0.0.1", 0), self.api.handler())
        self.addCleanup(server.server_close)
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        self.origin = f"http://127.0.0.1:{server.server_port}"
        self.adapter = self.make_adapter()
        self.check = StaffingConformance(self, "T19")
        self.demand = calculate_demand(overlapping_procedures())

    def make_adapter(self, **options):
        return OdooAttendanceAdapter(**{
            "origin": self.origin, "database": DATABASE, "company_id": COMPANY,
            "roster_series": "T19", "location": SITE, "window": PERIOD, "workers": WORKERS,
            "token_provider": lambda: "synthetic-odoo-key", "approval_export_provider": self.export,
            **options,
        })

    def export(self):
        return {
            "contract": APPROVAL_CONTRACT, "origin": self.origin, "database": DATABASE,
            "company_id": COMPANY, "approvals": self.approvals,
        }

    def assignment(self, employee):
        worker = WORKERS[employee]
        return StaffingAssignment(worker.staff_id, SITE, worker.role, worker.qualification, PROCEDURE)

    def baseline(self):
        return StaffScheduleEvidence(RosterSnapshot(
            "scheduler/published", at(8, 30), "synthetic-scheduler", "Published",
            (self.assignment(FIRST), self.assignment(CALLOUT)),
        ), (), None, ())

    def read(self, planning):
        return self.check.observe(self.adapter.reconcile("T19", planning))

    def variance(self, evidence):
        return compare_staffing(
            self.demand, evidence.published, period=PERIOD,
            revisions=evidence.revisions, attendance=evidence.attendance,
        )

    def test_scheduler_confirms_float_and_scoped_approval_leaves_two_rn_minutes_short(self):
        summary, = summarize_demand(self.demand, PERIOD.starts_at, PERIOD.ends_at)
        self.assertEqual((summary.peak_headcount, summary.staff_minutes), (2, 20))
        baseline = self.baseline()
        callout = RosterSnapshot("scheduler/callout", at(8, 45), "scheduler", "Callout", (self.assignment(FIRST),))
        planning = replace(baseline, revisions=(callout,))
        request = OpenShiftRequest(uuid4().hex, SITE, "RN", "procedure-qualified", PROCEDURE, 1)
        first = clock(1, FIRST, at(9, 10), at(9, 20))
        late = clock(2, FLOAT, at(9, 12), at(9, 20))
        self.api.rows = [first, late]

        pending = self.read(planning)
        self.check.expect_open_shift(pending, request, "pending")
        self.assertIsNone(pending.attendance)
        gap, = self.variance(pending).revised_gaps
        self.assertEqual((gap.starts_at, gap.ends_at, gap.staff_minutes), (at(9, 10), at(9, 20), 10))

        replacement = self.assignment(FLOAT)
        confirmed = RosterSnapshot("scheduler/confirmed", at(8, 50), "scheduler", "Float assigned",
                                   (self.assignment(FIRST), replacement))
        revised = replace(planning, revisions=(callout, confirmed), coverage_links=((request.correlation_id, replacement),))
        self.approvals = [signoff(first, segment(at(9, 10), at(9, 20)))]
        covered = self.read(revised)
        self.check.expect_open_shift(covered, request, "confirmed")
        self.assertEqual(covered.published, baseline.published)
        self.assertEqual(self.variance(covered).revised_gaps, ())
        self.assertEqual([interval.staff_id for interval in covered.attendance.worked_intervals],
                         [WORKERS[FIRST].staff_id])

        self.approvals.append(signoff(late, segment(at(9, 12), at(9, 20))))
        actual = self.read(revised)
        self.assertEqual(actual.attendance.roster_reference, confirmed.reference)
        self.assertEqual(actual.attendance.unresolved_exceptions, ())
        gap, = self.variance(actual).approved_attendance_gaps
        self.assertEqual((gap.starts_at, gap.ends_at, gap.staff_minutes), (at(9, 10), at(9, 12), 2))
        reads = [query for path, query in self.api.requests if path == ATTENDANCE_PATH]
        self.assertTrue(all("overtime_status" not in query["fields"] and "in_location" not in query["fields"]
                            for query in reads))

    def test_approved_segments_keep_breaks_and_other_sites_out_of_local_coverage(self):
        row = clock(1, FIRST, at(9, 8), at(9, 22), worked_hours=10 / 60)
        self.api.rows = [row]
        self.approvals = [signoff(
            row, segment(at(9, 9), at(9, 13)), segment(at(9, 14), at(9, 18), "Aurora"),
            segment(at(9, 19), at(9, 21)),
        )]
        actual = self.read(self.baseline()).attendance
        self.assertEqual([item.window for item in actual.worked_intervals],
                         [TimeWindow(at(9, 9), at(9, 13)), TimeWindow(at(9, 19), at(9, 21))])
        row["worked_hours"] = 11 / 60
        self.assertIsNone(self.read(self.baseline()).attendance)

    def test_open_technical_and_automatically_closed_records_supply_no_approved_work(self):
        row = clock(1, FIRST, at(9, 10), at(9, 20))
        self.approvals = [signoff(row, segment(at(9, 10), at(9, 20)))]
        for changes in ({"in_mode": "technical"}, {"out_mode": "auto_check_out"},
                        {"check_out": False, "out_mode": False, "worked_hours": 0.0}):
            with self.subTest(changes=changes):
                self.api.rows = [{**row, **changes}]
                self.assertIsNone(self.read(self.baseline()).attendance)

    def test_version_changes_and_withdrawn_signoffs_remove_approved_work(self):
        row = clock(1, FIRST, at(9, 10), at(9, 20))
        self.api.rows = [row]
        self.approvals = [signoff(row, segment(at(9, 10), at(9, 20)))]
        self.assertEqual(len(self.read(self.baseline()).attendance.worked_intervals), 1)
        row["write_date"] = "2026-11-26 18:01:00"
        self.assertIsNone(self.read(self.baseline()).attendance)
        self.approvals = [signoff(row, segment(at(9, 10), at(9, 20)))]
        self.assertEqual(len(self.read(self.baseline()).attendance.worked_intervals), 1)
        self.approvals.clear()
        self.assertIsNone(self.read(self.baseline()).attendance)

    def test_overnight_record_is_queried_by_overlap_and_clipped_to_report(self):
        end = at(9, 4)
        start = at(23, 58) - timedelta(days=1)
        row = clock(1, FIRST, start, end)
        self.api.rows = [row, clock(2, CALLOUT, at(8, 52), at(9, 0)),
                         clock(3, FLOAT, at(9, 30), at(9, 34))]
        self.approvals = [signoff(row, segment(start, end))]
        work, = self.read(self.baseline()).attendance.worked_intervals
        self.assertEqual(work.window, TimeWindow(PERIOD.starts_at, end))

    def test_company_and_provider_scope_are_enforced_and_empty_reads_are_valid(self):
        self.assertIsNone(self.read(self.baseline()).attendance)
        self.api.company_ids[FLOAT] = 77
        with self.assertRaisesRegex(OdooAttendanceError, "workforce"):
            self.read(self.baseline())
        self.api.company_ids[FLOAT] = COMPANY
        self.api.rows = [clock(1, 999, at(9, 12), at(9, 20))]
        self.api.unscoped = True
        with self.assertRaisesRegex(OdooAttendanceError, "invalid or inconsistent"):
            self.read(self.baseline())
        self.api.rows = []
        wrong = self.make_adapter(approval_export_provider=lambda: {**self.export(), "database": "other_db"})
        with self.assertRaisesRegex(OdooAttendanceError, "approval export"):
            wrong.reconcile("T19", self.baseline())

    def test_collection_limit_and_permissions_are_reported_as_unavailable(self):
        self.api.http_status = 403
        with self.assertRaisesRegex(OdooAttendanceError, "HTTP 403"):
            self.read(self.baseline())
        self.api.http_status = 200
        self.api.rows = [clock(1, FIRST, at(9, 10), at(9, 20)), clock(2, CALLOUT, at(9, 10), at(9, 20))]
        with patch("open_practice.odoo_adapter._ATTENDANCE_LIMIT", 1):
            with self.assertRaisesRegex(OdooAttendanceError, "read limit"):
                self.read(self.baseline())

    def test_changed_clock_rows_and_revoked_approvals_during_read_are_unavailable(self):
        first = clock(1, FIRST, at(9, 10), at(9, 20))
        self.api.rows = [first]
        self.approvals = [signoff(first, segment(at(9, 10), at(9, 20)))]
        self.api.revise_clock = True
        with self.assertRaisesRegex(OdooAttendanceError, "attendance changed"):
            self.read(self.baseline())
        self.api.revise_clock = False
        responses = iter((self.export(), {**self.export(), "approvals": []}))
        adapter = self.make_adapter(approval_export_provider=lambda: next(responses))
        with self.assertRaisesRegex(OdooAttendanceError, "approvals changed"):
            adapter.reconcile("T19", self.baseline())

    def test_overlapping_approved_segments_at_other_sites_withhold_conflicting_work(self):
        first = clock(1, FIRST, at(9, 10), at(9, 20))
        conflict = clock(2, FIRST, at(9, 12), at(9, 18))
        separate = clock(3, CALLOUT, at(9, 10), at(9, 20))
        self.api.rows = [first, conflict, separate]
        self.approvals = [
            signoff(first, segment(at(9, 10), at(9, 20))),
            signoff(conflict, segment(at(9, 12), at(9, 18), "Aurora")),
            signoff(separate, segment(at(9, 10), at(9, 20))),
        ]
        attendance = self.read(self.baseline()).attendance
        self.assertEqual([item.staff_id for item in attendance.worked_intervals], [WORKERS[CALLOUT].staff_id])
        self.assertIn("odoo/attendance/1", attendance.unresolved_exceptions)
