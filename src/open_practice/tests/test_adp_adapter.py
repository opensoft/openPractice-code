"""T-17 conformance against the ADP Workforce Now Team Time Cards response."""

import json
from dataclasses import replace
from datetime import date, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
from unittest import TestCase
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

from open_practice.adp_adapter import ADPAttendanceAdapter, ADPAttendanceError, ADPWorker
from open_practice.staff_schedule_provider import OpenShiftRequest, StaffScheduleEvidence
from open_practice.staffing_demand import calculate_demand, summarize_demand
from open_practice.staffing_variance import RosterSnapshot, StaffingAssignment, TimeWindow, compare_staffing
from open_practice.tests.qa_staffing import T13_STAFFING, load_qa_run
from open_practice.tests.staff_provider_conformance import StaffingConformance
from open_practice.tests.test_staffing_demand import DENVER_STANDARD_TIME, at, overlapping_procedures


PATH = "/time/v2/workers/AO-MANAGER/team-time-cards"
PERIOD = TimeWindow(at(9, 0), at(9, 30))
PROCEDURE = TimeWindow(at(9, 10), at(9, 20))
PAY_PERIOD_START = date(2026, 11, 22)
RUN = load_qa_run(T13_STAFFING)
FIRST, CALLOUT = (staff for staff, worker in RUN.items() if worker.assignment == "scheduled")
FLOAT, = (staff for staff, worker in RUN.items() if worker.assignment == "float")
WORKERS = {
    (f"AO-{staff}", "POSITION1"): ADPWorker(staff, worker.role, worker.specialty)
    for staff, worker in RUN.items()
}


def code(value):
    return {"codeValue": value}


def pair(ref, starts, ends, *, site="DEN", entry_code="REGULAR_PAY", **overrides):
    return {
        "entryID": ref,
        "entryDate": starts.date().isoformat(),
        "entryCode": code(entry_code),
        "entryTypeCode": code("timePairEntry"),
        "startPeriod": {"startDateTime": starts.isoformat()},
        "endPeriod": {"endDateTime": ends.isoformat()},
        "timeDuration": f"PT{int((ends - starts).total_seconds() // 60)}M",
        "laborAllocations": [{"allocationTypeCode": code("COST_NUMBER"), "allocationCode": code(site)}],
        **overrides,
    }


def card(staff, *entries, review="ManagerApproved"):
    associate = f"AO-{staff}"
    by_day = {}
    for entry in entries:
        by_day.setdefault(entry["entryDate"], []).append(entry)
    return {
        "associateOID": associate,
        "timeCards": [{
            "associateOID": associate, "positionID": "POSITION1", "timeCardID": f"CARD-{staff}",
            "timePeriod": {"startDate": PAY_PERIOD_START.isoformat(), "endDate": "2026-12-05"},
            "processingStatusCode": code("PROCESSED"), "exceptionsIndicator": False,
            "reviewStatusCode": code(review),
            "personLegalName": {"formattedName": "synthetic name outside staffing messages"},
            "dayEntries": [{"entryDate": day, "timeEntries": rows} for day, rows in by_day.items()],
        }],
    }


class SyntheticADP:
    def __init__(self):
        self.cards = []
        self.requests = []
        self.complete = True
        self.status = 200

    def handler(self):
        api = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_GET(self):
                target = urlsplit(self.path)
                params = parse_qs(target.query)
                api.requests.append((target.path, params))
                if (target.path != PATH or self.headers.get("Authorization") != "Bearer synthetic-adp-token"
                        or self.headers.get("orgoid") != "ORG-QA"
                        or self.headers.get("associateoid") != "AO-MANAGER"
                        or self.headers.get("roleCode") != "manager"):
                    self.send_response(403)
                    self.end_headers()
                    return
                self.send_response(api.status)
                if api.status == 302:
                    self.send_header("Location", "/other-site")
                if api.status != 200:
                    self.end_headers()
                    return
                body = json.dumps({
                    "teamTimeCards": api.cards,
                    "meta": {"totalNumber": len(api.cards), "completeIndicator": api.complete, "startSequence": 0},
                }).encode()
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        return Handler


class ADPConformanceTest(TestCase):
    def setUp(self):
        self.api = SyntheticADP()
        server = ThreadingHTTPServer(("127.0.0.1", 0), self.api.handler())
        self.addCleanup(server.server_close)
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        self.origin = f"http://127.0.0.1:{server.server_port}"
        self.adapter = self.make_adapter()
        self.check = StaffingConformance(self, "T17")
        self.demand = calculate_demand(overlapping_procedures())

    def make_adapter(self, **overrides):
        return ADPAttendanceAdapter(**{
            "token_provider": lambda: "synthetic-adp-token",
            "organization_oid": "ORG-QA", "manager_oid": "AO-MANAGER", "custom_filter": "qa-team",
            "roster_series": "T17", "location": "Denver", "window": PERIOD,
            "clock_zone": DENVER_STANDARD_TIME, "pay_period_start": PAY_PERIOD_START,
            "workers": WORKERS, "allocation_sites": {"DEN": "Denver", "AUR": "Aurora"},
            "working_codes": {"REGULAR_PAY"}, "origin": self.origin,
            **overrides,
        })

    def assignment(self, staff, window=PROCEDURE):
        return StaffingAssignment(staff, "Denver", RUN[staff].role, RUN[staff].specialty, window)

    def baseline(self):
        return StaffScheduleEvidence(RosterSnapshot(
            "scheduler/published", at(8, 30), "synthetic-scheduler", "Published",
            (self.assignment(FIRST), self.assignment(CALLOUT)),
        ), (), None, ())

    def read(self, planning):
        return self.check.observe(self.adapter.reconcile("T17", planning))

    def variance(self, evidence):
        return compare_staffing(
            self.demand, evidence.published, period=PERIOD, revisions=evidence.revisions,
            attendance=evidence.attendance,
        )

    def test_scheduler_publishes_float_and_adp_manager_approval_leaves_two_minutes_short(self):
        summary, = summarize_demand(self.demand, PERIOD.starts_at, PERIOD.ends_at)
        self.assertEqual((summary.peak_headcount, summary.staff_minutes), (2, 20))
        baseline = self.baseline()
        self.api.cards.append(card(FIRST, pair("FIRST", at(9, 10), at(9, 20))))
        float_group = card(FLOAT, pair("FLOAT", at(9, 12), at(9, 20)), review="EmployeeApproved")
        self.api.cards.append(float_group)
        callout = RosterSnapshot(
            "scheduler/callout", at(8, 45), "synthetic-scheduler", "Callout", (self.assignment(FIRST),),
        )
        planning = replace(baseline, revisions=(callout,))
        request = OpenShiftRequest(uuid4().hex, "Denver", "RN", "procedure-qualified", PROCEDURE, 1)
        pending = self.read(planning)
        self.check.expect_open_shift(pending, request, "pending")
        self.assertEqual([row.staff_id for row in pending.attendance.worked_intervals], [FIRST])
        gap, = self.variance(pending).revised_gaps
        self.assertEqual((gap.starts_at, gap.ends_at, gap.staff_minutes), (at(9, 10), at(9, 20), 10))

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
        self.assertEqual([row.staff_id for row in covered.attendance.worked_intervals], [FIRST])

        float_group["timeCards"][0]["reviewStatusCode"] = code("ManagerApproved")
        self.assertEqual(self.adapter.reconcile("T17", planning).coverage_status(request), "pending")
        actual = self.read(confirmed)
        self.assertEqual(actual.attendance.roster_reference, revised.reference)
        self.assertEqual(actual.attendance.unresolved_exceptions, ())
        gap, = self.variance(actual).approved_attendance_gaps
        self.assertEqual((gap.starts_at, gap.ends_at, gap.staff_minutes), (at(9, 10), at(9, 12), 2))
        self.assertNotIn("personLegalName", json.dumps(actual.as_provider_message("T17")))
        self.assertTrue(all(params["$expand"] == ["dayEntries"] and params["$filter"] == [
            "timeCards/timePeriod/startDate eq '2026-11-22'",
        ] for _, params in self.api.requests))

    def test_approval_cutoff_and_employee_review_do_not_credit_work(self):
        group = card(FIRST, pair("FIRST", at(9, 10), at(9, 20)), review="EmployeeApproved")
        self.api.cards = [group]
        self.assertIsNone(self.read(self.baseline()).attendance)
        entry_card = group["timeCards"][0]
        entry_card["reviewStatusCode"] = code("ManagerApproved")
        entry_card["timeCardApprovalTillDate"] = "2026-11-25"
        self.assertIsNone(self.read(self.baseline()).attendance)
        entry_card["timeCardApprovalTillDate"] = "2026-11-26"
        self.assertEqual([row.staff_id for row in self.read(self.baseline()).attendance.worked_intervals], [FIRST])

        starts, ends = at(18, 10), at(18, 20)
        late = pair("LATE", starts, ends)
        late["startPeriod"]["startDateTime"] = starts.astimezone(timezone.utc).isoformat()
        late["endPeriod"]["endDateTime"] = ends.astimezone(timezone.utc).isoformat()
        self.api.cards = [card(FIRST, late)]
        self.api.cards[0]["timeCards"][0]["timeCardApprovalTillDate"] = "2026-11-26"
        self.adapter = self.make_adapter(window=TimeWindow(at(18, 0), at(18, 30)))
        self.assertEqual([row.window for row in self.read(self.baseline()).attendance.worked_intervals],
                         [TimeWindow(starts, ends)])

    def test_breaks_hours_only_exceptions_and_unknown_allocations_stay_unresolved(self):
        entries = (
            pair("BREAK", at(9, 10), at(9, 20), breaks=[{"startTime": "09:13:00", "endTime": "09:15:00"}]),
            pair("TOTAL", at(9, 10), at(9, 20), entryTypeCode=code("hoursEntry")),
            pair("EXCEPTION", at(9, 10), at(9, 20), exceptions=[{"exceptionTypeCode": code("Missing")}]),
            pair("UNKNOWN-SITE", at(9, 10), at(9, 20), site="OTHER"),
            pair("DURATION", at(9, 10), at(9, 20), timeDuration="PT8M"),
            pair("PTO", at(9, 10), at(9, 20), entry_code="PTO"),
            pair("OK", at(9, 12), at(9, 20)),
        )
        self.api.cards = [card(FIRST, *entries)]
        approved = self.read(self.baseline()).attendance
        self.assertEqual([row.window for row in approved.worked_intervals], [TimeWindow(at(9, 12), at(9, 20))])
        self.assertEqual({ref.split("/")[-1] for ref in approved.unresolved_exceptions if ref.startswith("adp/")}, {
            "BREAK", "TOTAL", "EXCEPTION", "UNKNOWN-SITE", "DURATION",
        })

    def test_cross_site_overlap_is_withheld_and_other_staff_work_is_retained(self):
        self.api.cards = [
            card(FIRST, pair("NIGHT", at(23, 0) - timedelta(days=1), at(9, 15), site="AUR"),
                 pair("LOCAL", at(9, 14), at(9, 20))),
            card(CALLOUT, pair("ELIGIBLE", at(9, 10), at(9, 20))),
        ]
        approved = self.read(self.baseline()).attendance
        self.assertEqual([row.staff_id for row in approved.worked_intervals], [CALLOUT])
        self.assertTrue(any(ref.endswith("/LOCAL") for ref in approved.unresolved_exceptions))

    def test_other_site_approval_proves_zero_local_work(self):
        self.api.cards = [card(FIRST, pair("OTHER-SITE", at(9, 10), at(9, 20), site="AUR"))]
        evidence = self.read(self.baseline())
        self.assertEqual(evidence.attendance.worked_intervals, ())
        gap, = self.variance(evidence).approved_attendance_gaps
        self.assertEqual(gap.staff_minutes, 20)

    def test_access_errors_and_incomplete_or_cross_worker_payloads_fail_closed(self):
        self.api.complete = False
        self.assertIsNone(self.read(self.baseline()).attendance)  # ADP's documented empty response.
        self.api.cards = [card(FIRST)]
        with self.assertRaisesRegex(ADPAttendanceError, "incomplete"):
            self.read(self.baseline())
        self.api.complete = True
        self.api.cards[0]["timeCards"][0]["associateOID"] = "AO-OTHER-WORKER"
        with self.assertRaisesRegex(ADPAttendanceError, "inconsistent identities"):
            self.read(self.baseline())
        for status in (302, 401, 403, 429, 503):
            with self.subTest(status=status):
                self.api.status = status
                with self.assertRaisesRegex(ADPAttendanceError, f"HTTP {status}"):
                    self.read(self.baseline())
        self.assertTrue(all(path == PATH for path, _ in self.api.requests))
