"""T-20 against the TimeTrex Community JSON v2 wire contract."""

import json
from dataclasses import replace
from datetime import timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
from unittest import TestCase
from urllib.parse import parse_qs, urlsplit
from uuid import UUID

from open_practice.staff_schedule_provider import OpenShiftRequest, StaffScheduleEvidence
from open_practice.staffing_demand import calculate_demand, summarize_demand
from open_practice.staffing_variance import RosterSnapshot, TimeWindow, compare_staffing
from open_practice.tests.qa_staffing import T13_STAFFING, load_qa_run
from open_practice.tests.staff_provider_conformance import StaffingConformance
from open_practice.tests.test_staffing_demand import at, overlapping_procedures
from open_practice.timetrex_adapter import TimeTrexAdapter, TimeTrexError, TimeTrexWorker


def uid(value):
    return str(UUID(int=value))


ZERO, PERIOD_ID, DENVER, AURORA, MANAGER = map(uid, (0, 42, 44, 45, 46))
RUN = load_qa_run(T13_STAFFING)
WORKERS = {uid(key): TimeTrexWorker(staff, worker.role, worker.specialty)
           for key, (staff, worker) in enumerate(RUN.items(), 101)}
FIRST, CALLOUT = (key for key, worker in WORKERS.items() if RUN[worker.staff_id].assignment == "scheduled")
FLOAT, = (key for key, worker in WORKERS.items() if RUN[worker.staff_id].assignment == "float")
PERIOD = TimeWindow(at(9, 0), at(9, 30))
SHIFT = TimeWindow(at(9, 10), at(9, 20))
PUNCH_EDIT = "2026-11-26 17:00:00 UTC"
APPROVED = "2026-11-29 0:00:00 UTC"
COMPANY = "1001"


def wire_time(instant):
    clock = instant.astimezone(timezone.utc)
    return f"{clock.date()} {clock.hour}:{clock.minute:02d}:{clock.second:02d} UTC"


def schedule(ref, employee, *, branch=DENVER, status=10):
    return {"id": uid(ref), "user_id": employee, "status_id": status, "branch_id": branch,
            "start_time_stamp": int(SHIFT.starts_at.timestamp()), "end_time_stamp": int(SHIFT.ends_at.timestamp())}


class SyntheticTimeTrex:
    def __init__(self):
        self.users = [{"id": key, "company_id": COMPANY} for key in WORKERS]
        self.schedule = [schedule(501, FIRST), schedule(502, CALLOUT)]
        self.punches, self.totals, self.sheets, self.authorizations = [], [], [], []
        self.requests = []
        self.truncate = False
        self.deny = False
        self.change_during_read = False

    def work(self, ref, employee, start, end, branch=DENVER):
        common = {"user_id": employee, "branch_id": branch, "pay_period_id": PERIOD_ID,
                  "punch_control_id": uid(ref), "created_date": PUNCH_EDIT, "updated_date": None}
        self.punches.extend([
            {**common, "id": uid(ref + offset), "type_id": 10, "status_id": str(status),
             "transfer": False, "time_stamp": wire_time(instant)}
            for offset, status, instant in [(1, 10, start), (2, 20, end)]
        ])
        total = {**common, "id": uid(ref + 3), "object_type_id": 10, "override": False,
                 "start_time_stamp": wire_time(start), "end_time_stamp": wire_time(end),
                 "total_time": int((end - start).total_seconds())}
        self.totals.append(total)
        return total

    def verify(self, ref, employee, *, status=50, authorized=True, author=MANAGER):
        sheet = {"id": uid(ref), "user_id": employee, "pay_period_id": PERIOD_ID, "status_id": status,
                 "authorized": authorized, "created_date": "2026-11-28 22:00:00 UTC", "updated_date": APPROVED,
                 "start_date": "2026-11-22 7:00:00 UTC", "end_date": "2026-11-29 6:59:59 UTC"}
        self.sheets = [row for row in self.sheets if row["user_id"] != employee] + [sheet]
        self.authorizations.append({
            "id": uid(ref + 1), "object_id": uid(ref), "object_type_id": 90, "authorized": authorized,
            "created_by_id": author, "created_date": APPROVED, "updated_date": None,
        })
        return sheet

    def handler(self):
        api = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def send(self, envelope):
                body = json.dumps(envelope).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_POST(self):
                target = urlsplit(self.path)
                query = parse_qs(target.query)
                model = query["Class"][0].removeprefix("API")
                if (target.path != "/api/json/api.php" or query != {
                    "Class": ["API" + model], "Method": ["get" + model], "v": ["2"],
                } or self.headers.get("Cookie") != "SessionID=synthetic-timetrex"
                        or not self.headers.get("Referer", "").endswith(target.path)):
                    self.send_error(400)
                    return
                form = parse_qs(self.rfile.read(int(self.headers["Content-Length"])).decode())
                query, = json.loads(form["json"][0])
                api.requests.append((model, query))
                filters = query["filter_data"]
                if model == "User":
                    rows = [row for row in api.users if row["id"] in filters["id"]]
                elif model == "Schedule":
                    rows = [row for row in api.schedule if
                            (row["user_id"] in filters["include_user_ids"] or row["user_id"] == ZERO)
                            and row["branch_id"] in filters["schedule_branch_ids"]
                            and filters["start_date"] <= row["start_time_stamp"] <= filters["end_date"]]
                elif model == "Authorization":
                    rows = [row for row in api.authorizations if row["object_id"] in filters["object_id"]
                            and row["object_type_id"] == filters["object_type_id"]]
                else:
                    collection = {"Punch": api.punches, "UserDateTotal": api.totals,
                                  "PayPeriodTimeSheetVerify": api.sheets}[model]
                    rows = [row for row in collection if row["user_id"] in filters["user_id"]
                            and row["pay_period_id"] in filters["pay_period_id"]
                            and (model != "UserDateTotal" or row["object_type_id"] in filters["object_type_id"])]
                if api.deny and model == "Punch":
                    return self.send({"api_retval": False, "api_details": {"code": "PERMISSION", "pager": False}})
                columns = query["filter_columns"]
                rows = [{key: row[key] for key in columns} for row in rows]
                if model == "Punch" and api.change_during_read:
                    api.punches[0]["updated_date"] = "2026-11-26 17:01:00 UTC"
                if not rows:
                    return self.send({"api_retval": True, "api_details": {"code": "SUCCESS", "pager": False}})
                pager = {"current_page": 1, "is_last_page": not api.truncate, "total_rows": len(rows)}
                return self.send({"api_retval": rows, "api_details": {"code": False, "pager": pager}})

        return Handler


class TimeTrexConformanceTest(TestCase):
    def setUp(self):
        self.api = SyntheticTimeTrex()
        server = ThreadingHTTPServer(("127.0.0.1", 0), self.api.handler())
        self.addCleanup(server.server_close)
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        self.adapter = TimeTrexAdapter(
            f"http://127.0.0.1:{server.server_port}/api/json/api.php",
            session_provider=lambda: "synthetic-timetrex", company_id=COMPANY, pay_period_id=PERIOD_ID,
            roster_series="T20", location="Denver", window=PERIOD, workers=WORKERS,
            branches={DENVER: "Denver", AURORA: "Aurora"},
        )
        self.check = StaffingConformance(self, "T20")
        self.demand = calculate_demand(overlapping_procedures())

    def snapshot(self, reference, minute):
        return RosterSnapshot(reference, at(8, minute), "synthetic-scheduler", "Confirmed schedule",
                              self.adapter.read_scheduled_assignments())

    def baseline(self):
        return StaffScheduleEvidence(self.snapshot("scheduler/published", 30), (), None, ())

    def read(self, evidence):
        return self.check.observe(self.adapter.reconcile("T20", evidence))

    def variance(self, evidence):
        return compare_staffing(self.demand, evidence.published, period=PERIOD, revisions=evidence.revisions,
                                attendance=evidence.attendance)

    def test_scheduled_float_and_supervisor_verified_arrival_leave_two_rn_minutes_short(self):
        summary, = summarize_demand(self.demand, PERIOD.starts_at, PERIOD.ends_at)
        self.assertEqual((summary.peak_headcount, summary.staff_minutes), (2, 20))
        baseline = self.baseline()
        self.api.schedule[1]["status_id"] = 20
        self.api.schedule.append(schedule(503, ZERO))
        callout = self.snapshot("scheduler/callout", 45)
        plan = replace(baseline, revisions=(callout,))
        request = OpenShiftRequest("b1c6e0a589ad49a3b363f876dedd3321", "Denver", "RN",
                                   "procedure-qualified", SHIFT, 1)
        self.api.work(700, FIRST, at(9, 10), at(9, 20))
        self.api.work(710, FLOAT, at(9, 12), at(9, 20))
        self.api.verify(900, FIRST)
        self.api.verify(910, FLOAT, status=30, authorized=False)

        pending = self.read(plan)
        self.check.expect_open_shift(pending, request, "pending")
        gap, = self.variance(pending).revised_gaps
        self.assertEqual((gap.starts_at, gap.ends_at, gap.staff_minutes), (at(9, 10), at(9, 20), 10))

        self.api.schedule[-1]["user_id"] = FLOAT
        self.check.expect_open_shift(self.read(plan), request, "pending")
        revised = self.snapshot("scheduler/float-confirmed", 50)
        float_assignment, = (item for item in revised.assignments if item.staff_id == "RN-03")
        plan = replace(plan, revisions=(callout, revised), coverage_links=((request.correlation_id, float_assignment),))
        confirmed = self.read(plan)
        self.check.expect_open_shift(confirmed, request, "confirmed")
        self.assertEqual(self.variance(confirmed).revised_gaps, ())
        self.assertEqual(confirmed.published, baseline.published)
        self.assertEqual([item.staff_id for item in confirmed.attendance.worked_intervals], ["RN-01"])

        self.api.authorizations = [row for row in self.api.authorizations if row["object_id"] != uid(910)]
        self.api.verify(910, FLOAT)
        actual = self.read(plan)
        gap, = self.variance(actual).approved_attendance_gaps
        self.assertEqual((gap.starts_at, gap.ends_at, gap.staff_minutes), (at(9, 10), at(9, 12), 2))
        self.assertEqual(actual.attendance.unresolved_exceptions, ())
        self.assertEqual({row.staff_id for row in actual.published.assignments}, {"RN-01", "RN-02"})

    def test_employee_only_verification_and_withdrawal_supply_no_approved_work(self):
        baseline = self.baseline()
        self.api.work(700, FIRST, at(9, 10), at(9, 20))
        self.api.verify(900, FIRST, author=FIRST)
        self.assertIsNone(self.read(baseline).attendance)
        self.api.authorizations.clear()
        self.api.verify(900, FIRST)
        self.assertEqual(len(self.read(baseline).attendance.worked_intervals), 1)
        self.api.authorizations[0]["authorized"] = False
        self.assertIsNone(self.read(baseline).attendance)

    def test_edited_or_inconsistent_work_remains_unresolved(self):
        baseline = self.baseline()
        total = self.api.work(700, FIRST, at(9, 10), at(9, 20))
        self.api.verify(900, FIRST)
        for changes in ({"total_time": 480}, {"override": True},
                        {"start_time_stamp": wire_time(at(9, 11))}, {"updated_date": "2026-11-30 8:00:00 UTC"}):
            with self.subTest(changes=changes):
                self.api.totals = [{**total, **changes}]
                attendance = self.read(baseline).attendance
                self.assertEqual(attendance.worked_intervals, ())
                self.assertIn(f"timetrex/punch-control/{uid(700)}", attendance.unresolved_exceptions)

    def test_cross_site_overlap_does_not_double_credit_a_worker(self):
        baseline = self.baseline()
        self.api.work(700, FIRST, at(9, 10), at(9, 20))
        self.api.work(710, FIRST, at(9, 12), at(9, 18), AURORA)
        self.api.work(720, CALLOUT, at(9, 10), at(9, 20))
        self.api.verify(900, FIRST)
        self.api.verify(910, CALLOUT)
        work = self.read(baseline).attendance.worked_intervals
        self.assertEqual([item.staff_id for item in work], ["RN-02"])

    def test_disjoint_worked_pairs_preserve_the_break_and_clip_to_reporting_window(self):
        baseline = self.baseline()
        start = at(8, 58)
        self.api.work(700, FIRST, start, at(9, 14))
        self.api.work(710, FIRST, at(9, 16), at(9, 35))
        self.api.punches[1]["type_id"] = 20
        self.api.punches[2]["type_id"] = 20
        self.api.verify(900, FIRST)
        work = self.read(baseline).attendance.worked_intervals
        self.assertEqual([item.window for item in work],
                         [TimeWindow(at(9, 0), at(9, 14)), TimeWindow(at(9, 16), at(9, 30))])

    def test_unavailable_collection_scope_and_concurrent_edits_fail_closed(self):
        baseline = self.baseline()
        self.assertIsNone(self.read(baseline).attendance)
        self.api.work(700, FIRST, at(9, 10), at(9, 20))
        self.api.deny = True
        with self.assertRaisesRegex(TimeTrexError, "rejected"):
            self.read(baseline)
        self.api.deny = False
        self.api.truncate = True
        with self.assertRaisesRegex(TimeTrexError, "incomplete"):
            self.read(baseline)
        self.api.truncate = False
        self.api.users[1]["company_id"] = "1002"
        with self.assertRaisesRegex(TimeTrexError, "expected company"):
            self.read(baseline)
        self.api.users[1]["company_id"] = COMPANY
        self.api.change_during_read = True
        with self.assertRaisesRegex(TimeTrexError, "changed during reconciliation"):
            self.read(baseline)
