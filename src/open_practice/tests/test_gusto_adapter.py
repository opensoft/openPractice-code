"""T-14 conformance against the documented Gusto App Integrations wire format."""

import json
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
from unittest import TestCase
from urllib.parse import parse_qs, urlsplit
from uuid import UUID, uuid4, uuid5

from open_practice.gusto_adapter import GustoAttendanceAdapter, GustoWorker
from open_practice.gusto_time_client import GustoTimeClient, GustoTimeError
from open_practice.staff_schedule_provider import OpenShiftRequest, StaffScheduleEvidence
from open_practice.staffing_demand import calculate_demand, summarize_demand
from open_practice.staffing_variance import RosterSnapshot, StaffingAssignment, TimeWindow, compare_staffing
from open_practice.tests.qa_staffing import T13_STAFFING, load_qa_run
from open_practice.tests.staff_provider_conformance import StaffingConformance
from open_practice.tests.test_staffing_demand import at, overlapping_procedures


def identifier(label):
    return str(uuid5(UUID("11111111-0000-4000-8000-000000000014"), label))


DENVER_COMPANY = identifier("denver-company")
OTHER_COMPANY = identifier("other-company")
DENVER_JOB = identifier("denver-job")
OTHER_JOB = identifier("other-job")
PERIOD = TimeWindow(at(9, 0), at(9, 30))
PROCEDURE = TimeWindow(at(9, 10), at(9, 20))
RUN = load_qa_run(T13_STAFFING)
FIRST, CALLOUT = (staff_id for staff_id, worker in RUN.items() if worker.assignment == "scheduled")
FLOAT, = (staff_id for staff_id, worker in RUN.items() if worker.assignment == "float")


def sheet(ref, staff_id, *, start=None, end=None, hours="0.167", status="approved", **fields):
    return {
        "uuid": identifier(ref), "company_uuid": DENVER_COMPANY, "entity_type": "Employee",
        "entity_uuid": identifier(staff_id), "job_uuid": DENVER_JOB, "status": status,
        "shift_started_at": (start or PROCEDURE.starts_at).isoformat(),
        "shift_ended_at": (end or PROCEDURE.ends_at).isoformat(),
        "entries": [{"hours_worked": hours, "pay_classification": "Regular"}],
        "synced_to_payroll_at": None,
        "metadata": {"external_note": "synthetic metadata must stay outside staffing"},
        **fields,
    }


class SyntheticGusto:
    def __init__(self):
        self.rows = {DENVER_COMPANY: [], OTHER_COMPANY: []}
        self.tokens = {DENVER_COMPANY: "demo-denver-token", OTHER_COMPANY: "demo-other-token"}
        self.requests = []
        self.failure = None
        self.repeat_page = False
        self.api_version = "2026-06-15"

    def handler(self):
        api = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_GET(self):
                target = urlsplit(self.path)
                query = parse_qs(target.query)
                api.requests.append((target.path, query, self.headers.get("X-Gusto-API-Version")))
                if api.failure:
                    self.send_response(api.failure)
                    if api.failure == 302:
                        self.send_header("Location", "/redirect-target")
                    self.end_headers()
                    return
                for company, records in api.rows.items():
                    if target.path == f"/v1/companies/{company}/time_tracking/time_sheets":
                        break
                else:
                    self.send_error(404)
                    return
                if self.headers.get("Authorization") != f"Bearer {api.tokens[company]}":
                    self.send_error(403)
                    return
                if self.headers.get("X-Gusto-API-Version") != api.api_version or query.get("entity_type") != ["Employee"]:
                    self.send_error(400)
                    return
                page = int(query["page"][0])
                offset = 0 if api.repeat_page else page - 1
                self.send_response(200)
                self.send_header("X-Page", str(page))
                self.send_header("X-Total-Pages", str(len(records)))
                self.send_header("X-Total-Count", str(len(records)))
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(json.dumps(records[offset:offset + 1]).encode("utf-8"))

        return Handler


class GustoAttendanceConformanceTest(TestCase):
    def setUp(self):
        self.api = SyntheticGusto()
        server = ThreadingHTTPServer(("127.0.0.1", 0), self.api.handler())
        self.addCleanup(server.server_close)
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        self.origin = f"http://127.0.0.1:{server.server_port}"
        self.adapter = self.make_adapter()
        self.check = StaffingConformance(self, "T14")
        self.demand = calculate_demand(overlapping_procedures())

    def make_adapter(self, company=DENVER_COMPANY, job=DENVER_JOB, *, token_provider=None, location="Denver"):
        client = GustoTimeClient(company, token_provider or self.api.tokens.__getitem__, origin=self.origin)
        return GustoAttendanceAdapter(
            client, roster_series="T14", location=location, window=PERIOD,
            workers={
                identifier(staff_id): GustoWorker(staff_id, worker.role, worker.specialty, job)
                for staff_id, worker in RUN.items()
            },
        )

    def assignment(self, staff_id):
        worker = RUN[staff_id]
        return StaffingAssignment(staff_id, "Denver", worker.role, worker.specialty, PROCEDURE)

    def baseline(self):
        return StaffScheduleEvidence(RosterSnapshot(
            "scheduler/published", at(8, 30), "synthetic-scheduler", "Published",
            (self.assignment(FIRST), self.assignment(CALLOUT)),
        ), (), None, ())

    def read(self, planning):
        return self.check.observe(self.adapter.reconcile("T14", planning))

    def variance(self, evidence):
        return compare_staffing(
            self.demand, evidence.published, period=PERIOD, revisions=evidence.revisions,
            attendance=evidence.attendance,
        )

    def test_scheduler_confirms_float_and_gusto_approval_leaves_two_rn_minutes_short(self):
        summary, = summarize_demand(self.demand, PERIOD.starts_at, PERIOD.ends_at)
        self.assertEqual((summary.peak_headcount, summary.staff_minutes), (2, 20))
        baseline = self.baseline()
        self.assertIsNone(self.read(baseline).attendance)
        callout = RosterSnapshot(
            "scheduler/callout", at(8, 45), "synthetic-scheduler", "Callout", (self.assignment(FIRST),),
        )
        planning = replace(baseline, revisions=(callout,))
        request = OpenShiftRequest(uuid4().hex, "Denver", "RN", "procedure-qualified", PROCEDURE, 1)
        after_callout = self.read(planning)
        self.check.expect_open_shift(after_callout, request, "pending")
        shortage, = self.variance(after_callout).revised_gaps
        self.assertEqual((shortage.starts_at, shortage.ends_at, shortage.staff_minutes), (at(9, 10), at(9, 20), 10))

        float_card = sheet("float", FLOAT, start=at(9, 12), hours="0.133", status="pending")
        records = self.api.rows[DENVER_COMPANY]
        records.extend((sheet("original", FIRST), float_card))
        pending = self.read(planning)
        self.check.expect_open_shift(pending, request, "pending")
        self.assertEqual(pending.attendance.unresolved_exceptions, (f"gusto/time-sheet/{float_card['uuid']}",))

        replacement = RosterSnapshot(
            "scheduler/replacement", at(8, 50), "synthetic-scheduler", "Float published",
            (self.assignment(FIRST), self.assignment(FLOAT)),
        )
        confirmed_plan = replace(
            planning, revisions=(callout, replacement),
            coverage_links=((request.correlation_id, self.assignment(FLOAT)),),
        )
        covered = self.read(confirmed_plan)
        self.check.expect_open_shift(covered, request, "confirmed")
        self.assertEqual(covered.published, baseline.published)
        self.assertEqual(self.variance(covered).revised_gaps, ())
        self.assertEqual([row.staff_id for row in covered.attendance.worked_intervals], [FIRST])

        float_card["status"] = "approved"
        self.assertEqual(self.adapter.reconcile("T14", planning).coverage_status(request), "pending")
        actual = self.read(confirmed_plan)
        self.assertEqual(actual.attendance.roster_reference, replacement.reference)
        self.assertEqual(actual.attendance.unresolved_exceptions, ())
        self.assertNotIn("metadata", json.dumps(actual.as_provider_message("T14")))
        gap, = self.variance(actual).approved_attendance_gaps
        self.assertEqual((gap.starts_at, gap.ends_at, gap.staff_minutes), (at(9, 10), at(9, 12), 2))
        self.assertTrue(any(params["page"] == ["2"] for _, params, _ in self.api.requests))

    def test_approval_and_continuous_minutes_are_both_required(self):
        exact = sheet("rounded", FIRST, hours="0.167")
        incomplete = sheet("unknown-break-placement", CALLOUT, hours="0.100")
        open_card = sheet("open", FLOAT, shift_ended_at=None)
        records = self.api.rows[DENVER_COMPANY]
        records.extend((replace_status(exact, "pending"), replace_status(incomplete, "rejected"), open_card))
        self.assertIsNone(self.read(self.baseline()).attendance)
        records[:] = [exact, incomplete, open_card]
        attendance = self.read(self.baseline()).attendance
        self.assertEqual([row.staff_id for row in attendance.worked_intervals], [FIRST])
        self.assertCountEqual(attendance.unresolved_exceptions, [
            f"gusto/time-sheet/{incomplete['uuid']}", f"gusto/time-sheet/{open_card['uuid']}",
        ])
        records[1] = sheet("zero-work", CALLOUT, hours="0.000")
        self.assertEqual(self.read(self.baseline()).attendance.unresolved_exceptions,
                         (f"gusto/time-sheet/{open_card['uuid']}",))

    def test_job_and_company_scopes_keep_other_clinics_out(self):
        self.api.rows[DENVER_COMPANY].append(sheet("denver", FIRST))
        self.api.rows[OTHER_COMPANY].append(
            sheet("other", CALLOUT, company_uuid=OTHER_COMPANY, job_uuid=OTHER_JOB),
        )
        self.api.rows[DENVER_COMPANY].append(sheet("other-site", CALLOUT, job_uuid=OTHER_JOB))
        denver = self.read(self.baseline()).attendance
        self.assertEqual([row.staff_id for row in denver.worked_intervals], [FIRST])
        self.assertEqual(len(denver.unresolved_exceptions), 1)
        self.assertTrue(denver.unresolved_exceptions[0].startswith(f"scheduled/{CALLOUT}/"))
        other = self.make_adapter(OTHER_COMPANY, OTHER_JOB).reconcile("T14", self.baseline())
        self.assertEqual([row.staff_id for row in other.attendance.worked_intervals], [CALLOUT])

        self.api.rows[DENVER_COMPANY].append(sheet("cross-company", FLOAT, company_uuid=OTHER_COMPANY))
        with self.assertRaisesRegex(GustoTimeError, "outside the authorized company"):
            self.read(self.baseline())

    def test_same_company_overlapping_jobs_withhold_both_sites_without_sharing_references(self):
        local = sheet("clinic", FIRST)
        other = sheet("alf", FIRST, job_uuid=OTHER_JOB, start=at(9, 12), hours="0.133")
        other["entity_uuid"] = UUID(other["entity_uuid"]).hex
        records = self.api.rows[DENVER_COMPANY]
        records.extend([local, sheet("unaffected", CALLOUT), other])
        clinic = self.read(self.baseline())
        second = self.make_adapter(job=OTHER_JOB, location="ALF")
        roster = replace(self.baseline().published, assignments=(replace(self.assignment(FIRST), location="ALF"),))
        other_plan = StaffScheduleEvidence(roster, (), None, ())
        alf = second.reconcile("T14", other_plan)

        self.assertEqual(clinic.attendance.worked_intervals, (self.assignment(CALLOUT),))
        self.assertEqual(alf.attendance.worked_intervals, ())
        self.assertEqual(clinic.attendance.unresolved_exceptions, (f"gusto/time-sheet/{local['uuid']}",))
        self.assertEqual(alf.attendance.unresolved_exceptions, (f"gusto/time-sheet/{other['uuid']}",))
        gap, = self.variance(clinic).approved_attendance_gaps
        self.assertEqual((gap.headcount, gap.staff_minutes), (1, 10))

        # A correction to a non-overlapping job restores both sites at their shared boundary.
        records[-1] = sheet("alf", FIRST, job_uuid=OTHER_JOB, start=at(9, 20), end=at(9, 30))
        self.assertEqual(self.variance(self.read(self.baseline())).approved_attendance_gaps, ())
        updated = second.reconcile("T14", other_plan)
        assignment, = updated.attendance.worked_intervals
        self.assertEqual((assignment.location, assignment.window), ("ALF", TimeWindow(at(9, 20), at(9, 30))))
        # The original ALF assignment is still missing its scheduled 09:10 work.
        scheduled = f"scheduled/{FIRST}/{PROCEDURE.starts_at.isoformat()}"
        self.assertEqual(updated.attendance.unresolved_exceptions, (scheduled,))

    def test_break_without_placement_leaves_overlapping_site_credit_unresolved(self):
        local = sheet("clinic", FIRST, job_uuid=DENVER_JOB.upper())
        records = self.api.rows[DENVER_COMPANY]
        records.extend([local, sheet("unaffected", CALLOUT), sheet("alf", FIRST, job_uuid=OTHER_JOB)])
        for start, end in ((at(9, 10), at(9, 20)), (at(9, 18), at(9, 28))):
            with self.subTest(start=start):
                # Six approved minutes. The feed does not locate the other four minutes.
                records[-1] = sheet("alf", FIRST, job_uuid=OTHER_JOB, start=start, end=end, hours="0.100")
                attendance = self.read(self.baseline()).attendance
                self.assertEqual(attendance.worked_intervals, (self.assignment(CALLOUT),))
                self.assertEqual(attendance.unresolved_exceptions, (f"gusto/time-sheet/{local['uuid']}",))

    def test_unmapped_job_neither_supplies_attendance_nor_hides_a_missing_shift(self):
        records = self.api.rows[DENVER_COMPANY]
        records.append(sheet("local", FIRST))
        for job in (None, "", 42, "invalid", " "):
            with self.subTest(job=job):
                records[1:] = [sheet("unmapped", CALLOUT, job_uuid=job)]
                attendance = self.read(self.baseline()).attendance
                self.assertEqual(attendance.worked_intervals, (self.assignment(FIRST),))
                missing = f"scheduled/{CALLOUT}/{PROCEDURE.starts_at.isoformat()}"
                self.assertEqual(attendance.unresolved_exceptions, (missing,))

    def test_only_approved_work_with_a_valid_job_can_conflict(self):
        records = self.api.rows[DENVER_COMPANY]
        records.append(sheet("other", FIRST, job_uuid=OTHER_JOB))
        self.assertIsNone(self.read(self.baseline()).attendance)
        records.extend([sheet("local", FIRST), sheet("unaffected", CALLOUT)])
        for fields in ({"status": "pending"}, {"status": "rejected"}, {"hours": "0.000"},
                       {"shift_ended_at": None}, {"shift_started_at": "invalid"},
                       {"job_uuid": " "}, {"job_uuid": "invalid"}, {"hours": "1.00"}, {"job_uuid": None},
                       {"entity_uuid": "invalid"}, {"entity_uuid": None}):
            with self.subTest(fields=fields):
                records[0] = sheet("other", FIRST, **{"job_uuid": OTHER_JOB, **fields})
                result = self.read(self.baseline())
                self.assertEqual(self.variance(result).approved_attendance_gaps, ())
                self.assertEqual(result.attendance.unresolved_exceptions, ())

    def test_overlapping_timesheets_are_unresolved_and_disjoint_staff_still_reconcile(self):
        records = self.api.rows[DENVER_COMPANY]
        records.extend((
            sheet("long", FIRST, start=at(9, 0), end=at(9, 30), hours="0.500"),
            sheet("early-overlap", FIRST, start=at(9, 0), end=at(9, 10)),
            sheet("late-overlap", FIRST, start=at(9, 20), end=at(9, 30)),
            sheet("other-worker", CALLOUT),
        ))
        attendance = self.read(self.baseline()).attendance
        self.assertEqual([row.staff_id for row in attendance.worked_intervals], [CALLOUT])
        self.assertCountEqual(attendance.unresolved_exceptions, [
            f"gusto/time-sheet/{row['uuid']}" for row in records[:3]
        ])

    def test_unavailable_and_inconsistent_reads_are_not_empty_feeds(self):
        self.assertIsNone(self.read(self.baseline()).attendance)
        for status in (302, 403, 429, 503):
            with self.subTest(status=status):
                self.api.failure = status
                with self.assertRaisesRegex(GustoTimeError, f"HTTP {status}"):
                    self.read(self.baseline())
        self.assertFalse(any(path == "/redirect-target" for path, _, _ in self.api.requests))
        self.api.failure = None
        self.api.rows[DENVER_COMPANY].extend((sheet("one", FIRST), sheet("two", CALLOUT)))
        self.api.repeat_page = True
        with self.assertRaisesRegex(GustoTimeError, "duplicate timesheet"):
            self.read(self.baseline())

    def test_company_app_can_select_a_newer_api_version(self):
        self.api.api_version = "2026-12-01"
        client = GustoTimeClient(
            DENVER_COMPANY, self.api.tokens.__getitem__, origin=self.origin,
            api_version="2026-12-01",
        )
        self.assertEqual(client.time_sheets(), {})
        self.assertEqual([version for _, _, version in self.api.requests], ["2026-12-01"])


def replace_status(record, status):
    return {**record, "status": status}
