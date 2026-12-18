"""T-26 rehearsal over Frappe REST and opt-in acceptance against a test site."""

import json
import os
from dataclasses import dataclass, replace
from datetime import datetime
from http.client import IncompleteRead, RemoteDisconnected
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
from unittest import TestCase, skipUnless
from unittest.mock import MagicMock, patch
from urllib.parse import parse_qs, unquote, urlsplit
from uuid import uuid4

from open_practice.openhr_adapter import (
    ATTENDANCE, REQUEST, ROSTER, FrappeClient, FrappeHTTPError, OpenHRAdapter, OpenHRError, OpenShiftRequest,
)
from open_practice.session_desk import SessionDesk
from open_practice.session_desk_staffing import PROCEDURE_VISIT
from open_practice.staff_schedule_provider import assignment_fields
from open_practice.staffing_demand import calculate_demand, summarize_demand
from open_practice.staffing_variance import TimeWindow, compare_staffing, rank_replacements
from open_practice.tests.staff_provider_conformance import StaffingConformance
from open_practice.tests.test_staffing_demand import at, overlapping_procedures
from open_practice.tests.test_staffing_variance import REPORTING_PERIOD, rn_callout_scenario


def submit(manager, document):
    return manager.request(
        "/api/method/frappe.client.submit", method="POST", values={"doc": document}, response_key="message",
    )


def run_t26(test, service, manager):
    adapter = OpenHRAdapter(service)
    series = f"synthetic-t26-{uuid4().hex}"
    conformance = StaffingConformance(test, series)
    demand = calculate_demand(overlapping_procedures())
    interval, = demand
    test.assertEqual((interval.starts_at, interval.ends_at), (at(9, 10), at(9, 20)))
    summary, = summarize_demand(demand, REPORTING_PERIOD.starts_at, REPORTING_PERIOD.ends_at)
    test.assertEqual((summary.peak_headcount, summary.staff_minutes), (2, 20))

    published, callout, revised, worked, candidates = rn_callout_scenario()

    def roster_document(snapshot, sequence, request=None):
        rows = [assignment_fields(assignment) for assignment in snapshot.assignments]
        if request:
            rows[-1]["coverage_request"] = request.correlation_id
        return manager.create(ROSTER, {
            "roster_series": series,
            "sequence_number": sequence,
            "recorded_at_iso": snapshot.recorded_at.isoformat(),
            "reason": snapshot.reason,
            "assignments_json": json.dumps(rows),
        })

    def read():
        evidence = conformance.read(adapter)
        return evidence, compare_staffing(
            demand, evidence.published, period=REPORTING_PERIOD, revisions=evidence.revisions,
            attendance=evidence.attendance,
        )

    submit(manager, roster_document(published, 1))
    submit(manager, roster_document(callout, 2))
    evidence, after_callout = read()
    baseline = evidence.published
    test.assertEqual(baseline.assignments, published.assignments)
    test.assertEqual(after_callout.published_gaps, ())
    gap, = after_callout.revised_gaps
    test.assertEqual(
        (gap.starts_at, gap.ends_at, gap.headcount, gap.staff_minutes, gap.booking_ids),
        (at(9, 10), at(9, 20), 1, 10, ("procedure-1", "procedure-2")),
    )
    test.assertEqual(rank_replacements(gap, candidates, after_callout.revised), [candidates[1]])

    request = OpenShiftRequest(
        uuid4().hex, gap.location, gap.role, gap.qualification, TimeWindow(gap.starts_at, gap.ends_at), gap.headcount,
    )
    adapter.post_open_shift(request)
    adapter.post_open_shift(request)
    posted = service.get(REQUEST, request.correlation_id)
    test.assertEqual(posted["name"], request.correlation_id)
    with test.assertRaises(OpenHRError):
        adapter.post_open_shift(replace(request, headcount=2))
    evidence, pending = read()
    conformance.expect_open_shift(evidence, request, "pending")
    test.assertEqual(pending.revised_gaps, (gap,))

    draft = roster_document(revised, 3, request)
    with test.assertRaises(FrappeHTTPError) as denied:
        submit(service, draft)
    test.assertEqual(denied.exception.status, 403)
    evidence, pending = read()
    conformance.expect_open_shift(evidence, request, "pending")
    test.assertEqual(pending.revised_gaps, (gap,))

    confirmed = submit(manager, draft)
    evidence, covered = read()
    conformance.expect_open_shift(evidence, request, "confirmed")
    test.assertEqual(covered.revised.reference, confirmed["name"])
    test.assertEqual(covered.revised_gaps, ())
    test.assertEqual(covered.published, baseline)
    test.assertIsNone(covered.approved_attendance_gaps)

    attendance = manager.create(ATTENDANCE, {
        "roster_revision": confirmed["name"],
        "sequence_number": 1,
        "worked_intervals_json": json.dumps([assignment_fields(interval) for interval in worked.worked_intervals]),
        "exceptions_json": json.dumps(["synthetic-exception-follow-up"]),
    })
    evidence, before_approval = read()
    test.assertIsNone(before_approval.approved_attendance_gaps)

    submit(manager, attendance)
    evidence, actual = read()
    test.assertEqual(evidence.attendance.worked_intervals, worked.worked_intervals)
    test.assertEqual(evidence.attendance.unresolved_exceptions, ("synthetic-exception-follow-up",))
    short, = actual.approved_attendance_gaps
    test.assertEqual((short.starts_at, short.ends_at, short.headcount, short.staff_minutes), (at(9, 10), at(9, 12), 1, 2))
    test.assertEqual((actual.revised_to_actual[0].staff_id, actual.revised_to_actual[0].staff_minutes), ("float-rn", -2))
    test.assertEqual(actual.revised_gaps, ())
    test.assertEqual(actual.published, baseline)


@dataclass
class TestResources:
    records: dict
    posted_requests: list
    page_cap: tuple[str, int] | None = None

    def make_handler(self):
        resources = self
        store = self.records
        posted_requests = self.posted_requests

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def respond(self, value=None, status=200, key="data"):
                data = json.dumps({key: value}).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def actor(self):
                return {"token service:test": "service", "token manager:test": "manager"}.get(
                    self.headers.get("Authorization")
                )

            def do_GET(self):
                if self.actor() is None:
                    self.respond(status=401)
                    return
                url = urlsplit(self.path)
                _, _, _, doctype, *name = (unquote(part) for part in url.path.split("/"))
                records = store[doctype]
                if name:
                    document = records.get(name[0])
                    self.respond(document, 200 if document else 404)
                    return
                query = parse_qs(url.query)
                filters = json.loads(query["filters"][0])
                rows = [doc for doc in records.values() if all(doc.get(key) == value for key, _, value in filters)]
                descending = query["order_by"] == ["sequence_number desc, name desc"]
                rows.sort(key=lambda row: (row["sequence_number"], row["name"]), reverse=descending)
                start, page_size = int(query["limit_start"][0]), int(query["limit_page_length"][0])
                if resources.page_cap and resources.page_cap[0] == doctype:
                    page_size = min(page_size, resources.page_cap[1])
                fields = json.loads(query["fields"][0])
                self.respond([{key: row[key] for key in fields if key in row} for row in rows[start:start + page_size]])

            def do_POST(self):
                actor = self.actor()
                if actor is None:
                    self.respond(status=401)
                    return
                values = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                if self.path == "/api/method/frappe.client.submit":
                    if actor != "manager":
                        self.respond(status=403)
                        return
                    document = values["doc"]
                    persisted = store[document["doctype"]][document["name"]]
                    persisted["docstatus"] = 1
                    persisted["modified_by"] = actor
                    self.respond(persisted, key="message")
                    return
                doctype = unquote(self.path.rsplit("/", 1)[-1])
                if (doctype == REQUEST) != (actor == "service"):
                    self.respond(status=403)
                    return
                if doctype == REQUEST:
                    posted_requests.append(values)
                name = values.get("correlation_id") or uuid4().hex
                if name in store[doctype]:
                    self.respond(status=409)
                    return
                document = {**values, "name": name, "docstatus": 0, "doctype": doctype, "owner": actor}
                store[doctype][name] = document
                self.respond(document)

        return Handler


def serve_resources(test, resources):
    server = test.enterContext(ThreadingHTTPServer(("127.0.0.1", 0), resources.make_handler()))
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    test.addCleanup(thread.join)
    test.addCleanup(server.shutdown)
    return f"http://127.0.0.1:{server.server_port}"


class OpenHRConcurrentReadTest(TestCase):
    """Change a submitted stream between REST calls on the same saved procedures."""

    def setUp(self):
        resources = TestResources({doctype: {} for doctype in (ROSTER, ATTENDANCE, REQUEST)}, [])
        url = serve_resources(self, resources)
        self.resources = resources
        self.service = FrappeClient(url, "service", "test")
        self.manager = FrappeClient(url, "manager", "test")
        self.adapter = OpenHRAdapter(self.service)
        self.series = "synthetic-clinic"
        self.conformance = StaffingConformance(self, self.series)
        self.day = at(9, 10).date()
        self.path = Path(self.enterContext(TemporaryDirectory())) / "appointments.sqlite"
        desk = SessionDesk(self.path)
        self.ids = sorted(str(desk.book({
            "patient": patient, "location": "clinic", "mode": "in-person", "day": self.day.isoformat(),
            "time": "09:10", "visit_type": PROCEDURE_VISIT,
        })["id"]) for patient in ("demo-02", "demo-03"))
        published, self.callout, revised, self.worked, _ = rn_callout_scenario(location="clinic")
        self.request = OpenShiftRequest(uuid4().hex, "clinic", "RN", "procedure-qualified",
                                        TimeWindow(at(9, 10), at(9, 20)), 1)
        self.publish(published, 1)
        self.publish(self.callout, 2)
        self.adapter.post_open_shift(self.request)
        self.baseline = self.read("pending", 10, None).published
        self.confirmed = self.publish(revised, 3, replacement=True)
        self.read("confirmed", 0, None)

    def publish(self, snapshot, sequence, *, replacement=False):
        assignments = [assignment_fields(row) for row in snapshot.assignments]
        if replacement:
            assignments[-1]["coverage_request"] = self.request.correlation_id
        return submit(self.manager, self.manager.create(ROSTER, {
            "roster_series": self.series, "sequence_number": sequence, "reason": snapshot.reason,
            "recorded_at_iso": snapshot.recorded_at.isoformat(), "assignments_json": json.dumps(assignments),
        }))["name"]

    def approve(self, sequence, intervals, *, revision=None):
        submit(self.manager, self.manager.create(ATTENDANCE, {
            "roster_revision": revision or self.confirmed, "sequence_number": sequence,
            "worked_intervals_json": json.dumps([assignment_fields(row) for row in intervals]),
            "exceptions_json": "[]",
        }))

    def read(self, expected, planned, worked):
        evidence = self.conformance.read(self.adapter)
        self.conformance.expect_open_shift(evidence, self.request, expected)
        row, = SessionDesk(self.path).staffing(self.day, lambda *_: evidence)
        demand, = row["demand"]
        self.assertEqual((demand["booking_ids"], demand["headcount"], demand["staff_minutes"]), (self.ids, 2, 20))
        self.assertEqual(row["coverage"]["published"], [])
        for kind, minutes in (("revised", planned), ("approved", worked)):
            gaps = row["coverage"][kind]
            if minutes in (0, None):
                self.assertEqual(gaps, [] if minutes == 0 else None)
                continue
            gap, = gaps
            self.assertEqual((gap["booking_ids"], gap["headcount"], gap["staff_minutes"]), (self.ids, 1, minutes))
            self.assertEqual(datetime.fromisoformat(gap["starts_at"]), at(9, 10))
            self.assertEqual(datetime.fromisoformat(gap["ends_at"]), at(9, 10 + minutes))
        return evidence

    def change_during_attendance(self, update, *, on_read=1):
        names = self.service.names
        reads = 0

        def read_names(doctype, filters, **options):
            nonlocal reads
            observed = list(names(doctype, filters, **options))
            if doctype == ATTENDANCE:
                reads += 1
                if reads == on_read:
                    update()
            return observed

        with patch.object(self.service, "names", side_effect=read_names), self.assertRaises(OpenHRError):
            self.adapter.get_staffing(self.series)
        self.assertGreaterEqual(reads, on_read)

    def test_short_roster_page_does_not_hide_float_withdrawal(self):
        self.publish(replace(self.callout, recorded_at=at(9, 8), reason="Float withdrawn"), 4)
        self.resources.page_cap = ROSTER, 3
        self.assertEqual(self.read("pending", 10, None).published, self.baseline)

    def test_short_attendance_page_does_not_credit_withdrawn_float(self):
        self.approve(1, self.worked.worked_intervals)
        self.approve(2, self.worked.worked_intervals[:1])
        self.resources.page_cap = ATTENDANCE, 1
        self.assertEqual(self.read("confirmed", 0, 10).published, self.baseline)
        self.approve(3, self.worked.worked_intervals)
        self.assertEqual(self.read("confirmed", 0, 2).published, self.baseline)

    def test_detail_must_belong_to_the_listed_revision(self):
        request = self.service.request

        def wrong_detail(path):
            rows = request(path)
            for row in rows:
                if row["name"] == self.confirmed and "assignments_json" in row:
                    row["name"] = "other-revision"
            return rows

        with patch.object(self.service, "request", side_effect=wrong_detail), patch.object(
            self.service, "names", wraps=self.service.names,
        ) as listings, self.assertRaises(OpenHRError):
            self.adapter.get_staffing(self.series)
        self.assertEqual([call.args[0] for call in listings.call_args_list], [ROSTER])

    @patch("open_practice.openhr_adapter.PAGE_SIZE", 2)
    def test_withdrawal_during_second_attendance_read_reopens_gap(self):
        withdrawn = replace(self.callout, recorded_at=at(9, 8), reason="Float withdrawn")
        self.change_during_attendance(lambda: self.publish(withdrawn, 4), on_read=2)
        self.assertEqual(self.read("pending", 10, None).published, self.baseline)

    def test_withdrawn_assignment_cannot_leave_float_confirmed_during_read(self):
        self.approve(1, self.worked.worked_intervals)
        self.read("confirmed", 0, 2)
        withdrawn = replace(self.callout, recorded_at=at(9, 8), reason="Float withdrawn")

        def withdraw():
            new_revision = self.publish(withdrawn, 4)
            # openHR carries already approved work forward until the manager withdraws it.
            self.approve(1, self.worked.worked_intervals, revision=new_revision)

        self.change_during_attendance(withdraw)
        self.assertEqual(self.read("pending", 10, 2).published, self.baseline)

    def test_new_approval_cannot_look_like_an_empty_feed_during_read(self):
        self.change_during_attendance(lambda: self.approve(1, self.worked.worked_intervals))
        self.assertEqual(self.read("confirmed", 0, 2).published, self.baseline)

    def test_withdrawn_approval_cannot_leave_float_hours_credited_during_read(self):
        self.approve(1, self.worked.worked_intervals)
        self.read("confirmed", 0, 2)
        self.change_during_attendance(lambda: self.approve(2, self.worked.worked_intervals[:1]))
        self.assertEqual(self.read("confirmed", 0, 10).published, self.baseline)
        self.approve(3, self.worked.worked_intervals)
        self.assertEqual(self.read("confirmed", 0, 2).published, self.baseline)


class OpenHRAdapterTest(TestCase):
    def test_interrupted_responses_raise_the_provider_unavailable_error(self):
        client = FrappeClient("http://127.0.0.1", "synthetic-key", "synthetic-secret")
        for problem in (RemoteDisconnected(), IncompleteRead(b"{}", 20)):
            with self.subTest(error=type(problem).__name__):
                client._opener = MagicMock()
                if isinstance(problem, RemoteDisconnected):
                    client._opener.open.side_effect = problem
                else:
                    client._opener.open.return_value.__enter__.return_value.read.side_effect = problem
                with self.assertRaisesRegex(OpenHRError, "Could not reach openHR"):
                    client.get(ROSTER, "synthetic-revision")

    def test_read_budget_runs_across_calls(self):
        with patch("open_practice.openhr_adapter.monotonic", side_effect=[0, 5, 6]):
            client = FrappeClient("https://hr.example.test", "fixture", "fixture", timeout=2, total_timeout=6)
            client._opener = MagicMock()
            client._opener.open.side_effect = OSError
            with self.assertRaises(OpenHRError):
                client.get(ROSTER, "synthetic")
            self.assertEqual(client._opener.open.call_args.kwargs["timeout"], 1)
            with self.assertRaises(OpenHRError):
                client.get(ROSTER, "synthetic")
            self.assertEqual(client._opener.open.call_count, 1)

    def test_expired_final_response_and_slow_incremental_body_are_not_accepted(self):
        for chunks in ([b'{"data":[]}', b''], [b'{"data":', b'[', b']}', b'']):
            with self.subTest(chunks=chunks), patch("open_practice.openhr_adapter.monotonic") as clock:
                clock.return_value = 0
                client = FrappeClient("https://hr.example.test", "fixture", "fixture", total_timeout=6)
                client._opener = MagicMock()
                response = client._opener.open.return_value.__enter__.return_value
                stream = iter(chunks)

                def read(_size):
                    clock.return_value += 3
                    return next(stream)

                response.read1.side_effect = read
                with self.assertRaisesRegex(OpenHRError, "time budget"):
                    client.get(ATTENDANCE, "synthetic")
                self.assertEqual(response.read1.call_count, 2)

    def test_t26_workflow_over_loopback_frappe_rest(self):
        resources = TestResources({doctype: {} for doctype in (ROSTER, ATTENDANCE, REQUEST)}, [])
        url = serve_resources(self, resources)
        run_t26(self, FrappeClient(url, "service", "test"), FrappeClient(url, "manager", "test"))
        posted, = resources.posted_requests
        self.assertEqual(set(posted), {
            "correlation_id", "location_ref", "staff_role", "qualification", "starts_at_iso", "ends_at_iso", "headcount",
        })


@skipUnless(os.environ.get("OPENHR_T26_URL"), "No openHR test site configured")
class OpenHRSiteAcceptanceTest(TestCase):
    def test_t26_against_openhr_test_site(self):
        url = os.environ["OPENHR_T26_URL"]
        service = FrappeClient(url, os.environ["OPENHR_T26_SERVICE_KEY"], os.environ["OPENHR_T26_SERVICE_SECRET"])
        manager = FrappeClient(url, os.environ["OPENHR_T26_MANAGER_KEY"], os.environ["OPENHR_T26_MANAGER_SECRET"])
        identity_path = "/api/method/frappe.auth.get_logged_user"
        service_user = service.request(identity_path, response_key="message")
        manager_user = manager.request(identity_path, response_key="message")
        self.assertNotIn(service_user, ("Guest", "Administrator", manager_user))
        self.assertNotIn(manager_user, ("Guest", "Administrator"))
        run_t26(self, service, manager)
