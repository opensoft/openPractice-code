"""T-13 against a loopback fixture with the Microsoft Graph v1.0 wire shape."""

import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, Thread
from unittest import TestCase
from urllib.parse import parse_qs, urlsplit
from uuid import UUID, uuid4, uuid5

from open_practice.staff_schedule_provider import OpenShiftRequest
from open_practice.staffing_demand import calculate_demand, summarize_demand
from open_practice.staffing_variance import TimeWindow, compare_staffing
from open_practice.teams_shifts_adapter import TeamsShiftsAdapter, TeamsShiftsRoster, TeamsShiftsWorker
from open_practice.teams_shifts_client import TeamsShiftsClient, TeamsShiftsError, TeamsShiftsHTTPError
from open_practice.tests.qa_staffing import QA_STAFF, T13_STAFFING, load_qa_run
from open_practice.tests.staff_provider_conformance import StaffingConformance, validate_provider_message
from open_practice.tests.test_staffing_demand import at, overlapping_procedures


TEAM = "11111111-0000-4000-8000-000000000013"
GROUP = "TAG-denver-procedure"
BASE_PATH = f"/v1.0/teams/{TEAM}/schedule"
LOOPBACK_USERS = {staff_id: str(uuid5(UUID(TEAM), staff_id)) for staff_id in QA_STAFF}
T13_RUN = load_qa_run(T13_STAFFING)
ORIGINAL, CALLOUT = (LOOPBACK_USERS[staff_id] for staff_id, row in T13_RUN.items() if row.assignment == "scheduled")
FLOAT, = (LOOPBACK_USERS[staff_id] for staff_id, row in T13_RUN.items() if row.assignment == "float")
PERIOD = TimeWindow(at(9, 0), at(9, 30))
PROCEDURE = TimeWindow(at(9, 10), at(9, 20))


def shift(ref, worker, *, draft=False):
    interval = {"startDateTime": at(9, 10).isoformat(), "endDateTime": at(9, 20).isoformat()}
    return {
        "id": ref, "schedulingGroupId": GROUP, "userId": worker,
        "draftShift": interval if draft else None, "sharedShift": None if draft else interval,
    }


def card(ref, worker, start, *, confirmed="none", breaks=()):
    return {
        "id": ref, "userId": worker, "state": "clockedOut", "confirmedBy": confirmed,
        "clockInEvent": {"dateTime": start.isoformat()},
        "clockOutEvent": {"dateTime": at(9, 20).isoformat()},
        "breaks": list(breaks),
    }


class SyntheticGraph:
    def __init__(self):
        self.shifts = {
            "first": shift("first", ORIGINAL),
            "callout": shift("callout", CALLOUT),
        }
        self.open_shifts = {}
        self.claims = {}
        self.cards = {}
        self.posts = []
        self.queries = []
        self.pause_timecards = None
        self.drop_create_reply = False
        self.throttle_next_create = False
        self.bearer_token = "TEST_TEAMS_SHIFTS"

    def handler(self):
        fixture = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def reply(self, status, data):
                content = json.dumps(data).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(content)))
                self.end_headers()
                self.wfile.write(content)

            def do_GET(self):
                target = urlsplit(self.path)
                collections = {
                    f"{BASE_PATH}/shifts": fixture.shifts,
                    f"{BASE_PATH}/openShifts": fixture.open_shifts,
                    f"{BASE_PATH}/openShiftChangeRequests": fixture.claims,
                    f"{BASE_PATH}/timeCards": fixture.cards,
                }
                if self.headers.get("Authorization") != f"Bearer {fixture.bearer_token}":
                    return self.reply(401, {})
                if target.path not in collections:
                    return self.reply(404, {})
                fixture.queries.append(self.path)
                rows = list(collections[target.path].values())
                query = parse_qs(target.query)
                if target.path.endswith("/shifts") and "$filter" in query:
                    return self.reply(400, {"error": {"code": "BadRequest"}})
                if target.path.endswith(("/shifts", "/timeCards")) and len(rows) > 1:
                    if "$skiptoken" not in query:
                        continuation = target.query + "&" if target.query else ""
                        return self.reply(200, {
                            "value": rows[:1],
                            "@odata.nextLink":
                                f"http://127.0.0.1:{self.server.server_port}{target.path}?{continuation}$skiptoken=next",
                        })
                    if target.path.endswith("/timeCards") and fixture.pause_timecards:
                        entered, release = fixture.pause_timecards
                        entered.set()
                        if not release.wait(8):
                            return self.reply(504, {})
                    rows = rows[1:]
                self.reply(200, {"value": rows})

            def do_POST(self):
                if self.headers.get("Authorization") != f"Bearer {fixture.bearer_token}":
                    return self.reply(401, {})
                if self.path != f"{BASE_PATH}/openShifts":
                    return self.reply(404, {})
                values = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                fixture.posts.append(values)
                if fixture.throttle_next_create:
                    fixture.throttle_next_create = False
                    return self.reply(429, {"error": {"code": "TooManyRequests"}})
                ref = "open-" + str(len(fixture.posts))
                row = {"id": ref, "sharedOpenShift": None, **values}
                fixture.open_shifts[ref] = row
                if fixture.drop_create_reply:
                    self.close_connection = True
                    return
                self.reply(200, row)

        return Handler


class TeamsShiftsConformanceTest(TestCase):
    def setUp(self):
        self.fixture = SyntheticGraph()
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), self.fixture.handler())
        self.addCleanup(self.server.server_close)
        thread = Thread(target=self.server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(self.server.shutdown)
        self.temp = self.enterContext(TemporaryDirectory())
        self.roster = TeamsShiftsRoster("T13", "Denver", GROUP, PERIOD)
        self.client = TeamsShiftsClient(
            TEAM, lambda: "TEST_TEAMS_SHIFTS", origin=f"http://127.0.0.1:{self.server.server_port}",
        )
        self.adapter = self.make_adapter()
        self.checks = StaffingConformance(self, self.roster.series)
        self.demand = calculate_demand(overlapping_procedures())

    def make_adapter(self, run=T13_RUN, *, roster=None, history="roster.sqlite3"):
        workers = {
            LOOPBACK_USERS[staff_id]: TeamsShiftsWorker(staff_id, row.role, row.specialty)
            for staff_id, row in run.items()
        }
        return TeamsShiftsAdapter(
            self.client, roster or self.roster, workers=workers, history_path=Path(self.temp) / history,
        )

    def read(self):
        evidence = self.checks.read(self.adapter)
        return evidence, compare_staffing(
            self.demand, evidence.published, period=PERIOD,
            revisions=evidence.revisions, attendance=evidence.attendance,
        )

    def request(self):
        return OpenShiftRequest(uuid4().hex, "Denver", "RN", "procedure-qualified", PROCEDURE, 1)

    def test_paged_shifts_include_coverage_starting_before_the_window(self):
        callout = self.fixture.shifts["callout"]["sharedShift"]
        callout["startDateTime"] = at(8, 50).isoformat()
        callout["endDateTime"] = at(10, 0).isoformat()
        evidence, result = self.read()
        self.assertCountEqual([row.staff_id for row in evidence.published.assignments], ["RN-01", "RN-02"])
        self.assertEqual(result.published_gaps, ())

    def test_t13_published_float_and_manager_confirmed_0912_arrival(self):
        summary, = summarize_demand(self.demand, PERIOD.starts_at, PERIOD.ends_at)
        self.assertEqual((summary.peak_headcount, summary.staff_minutes), (2, 20))
        _, baseline = self.read()
        self.assertEqual(baseline.published_gaps, ())
        self.assertCountEqual([row.staff_id for row in baseline.published.assignments],
                              ["RN-01", "RN-02"])
        self.assertTrue(any("$skiptoken" in query for query in self.fixture.queries))

        del self.fixture.shifts["callout"]
        copied = shift("copied-without-assignee", FLOAT)
        del copied["userId"]
        self.fixture.shifts[copied["id"]] = copied
        _, after_callout = self.read()
        shortage, = after_callout.revised_gaps
        self.assertEqual(
            (shortage.starts_at, shortage.ends_at, shortage.headcount, shortage.staff_minutes, shortage.booking_ids),
            (at(9, 10), at(9, 20), 1, 10, ("procedure-1", "procedure-2")),
        )

        request = self.request()
        self.adapter.post_open_shift(request)
        self.make_adapter().post_open_shift(request)
        self.assertEqual(len(self.fixture.posts), 1)
        ref, = self.fixture.open_shifts
        open_shift = self.fixture.open_shifts[ref]
        posted = open_shift["draftOpenShift"]
        self.assertEqual(posted["openSlotCount"], 1)
        self.assertEqual(posted["notes"], "openPractice coverage " + request.correlation_id)
        self.assertNotIn("procedure-1", json.dumps(self.fixture.posts))
        evidence, draft = self.read()
        self.checks.expect_open_shift(evidence, request, "pending")
        self.assertEqual(draft.revised_gaps, (shortage,))

        open_shift["sharedOpenShift"], open_shift["draftOpenShift"] = posted, None
        self.fixture.claims["claim"] = {
            "id": "claim", "openShiftId": ref, "senderUserId": FLOAT, "state": "approved",
        }
        self.fixture.shifts["float"] = shift("float", FLOAT, draft=True)
        evidence, assigned_draft = self.read()
        self.checks.expect_open_shift(evidence, request, "pending")
        self.assertEqual(assigned_draft.revised_gaps, (shortage,))

        self.fixture.shifts["float"] = shift("float", FLOAT)
        self.adapter = self.make_adapter()
        evidence, published = self.read()
        self.checks.expect_open_shift(evidence, request, "confirmed")
        self.assertEqual(published.revised_gaps, ())
        self.assertEqual(published.published, baseline.published)
        self.assertCountEqual([row.staff_id for row in evidence.current.assignments],
                              ["RN-01", "RN-03"])

        self.fixture.cards.update({
            "first-card": card("first-card", ORIGINAL, at(9, 10)),
            "float-card": card("float-card", FLOAT, at(9, 12), confirmed="user"),
        })
        clock = self.adapter.get_clock_events(PERIOD)
        validate_provider_message(self.checks.validator, clock)
        self.assertIn({
            "reference": "timeCard/float-card/in", "staff_id": "RN-03", "direction": "in",
            "at": at(9, 12).astimezone(PERIOD.starts_at.tzinfo).isoformat(),
        }, clock["data"]["records"])
        evidence, employee_confirmed = self.read()
        self.assertIsNone(evidence.attendance)
        self.assertIsNone(employee_confirmed.approved_attendance_gaps)

        self.fixture.cards["first-card"]["confirmedBy"] = "manager"
        evidence, partially_approved = self.read()
        self.assertEqual([row.staff_id for row in evidence.attendance.worked_intervals], ["RN-01"])
        self.assertEqual(evidence.attendance.unresolved_exceptions, ("timeCard/float-card",))
        self.assertEqual(partially_approved.approved_attendance_gaps, (shortage,))

        self.fixture.cards["float-card"]["confirmedBy"] = "manager"
        evidence, approved = self.read()
        actual, = approved.approved_attendance_gaps
        self.assertEqual((actual.starts_at, actual.ends_at, actual.headcount, actual.staff_minutes),
                         (at(9, 10), at(9, 12), 1, 2))
        float_work, = [row.window for row in evidence.attendance.worked_intervals if row.staff_id == "RN-03"]
        self.assertEqual(float_work, TimeWindow(at(9, 12), at(9, 20)))
        self.assertEqual(evidence.attendance.unresolved_exceptions, ())
        self.assertEqual(approved.revised_gaps, ())
        self.assertEqual(approved.published, baseline.published)

    def test_another_run_can_rotate_staff_and_exclude_a_float_with_the_wrong_specialty(self):
        config = Path(self.temp) / "rotate_rns.json"
        config.write_text(json.dumps({
            "RN-03": {"specialty": "procedure-qualified", "assignment": "scheduled"},
            "RN-02": {"specialty": "procedure-qualified", "assignment": "scheduled"},
            "RN-01": {"specialty": "triage-qualified", "assignment": "float"},
        }), encoding="utf-8")
        run = load_qa_run(config)
        self.fixture.shifts = {
            staff_id: shift(staff_id, LOOPBACK_USERS[staff_id])
            for staff_id, row in run.items()
            if row.assignment == "scheduled"
        }
        self.adapter = self.make_adapter(run)
        baseline, _ = self.read()
        self.assertCountEqual([row.staff_id for row in baseline.published.assignments], ["RN-02", "RN-03"])

        del self.fixture.shifts["RN-02"]
        request = self.request()
        self.adapter.post_open_shift(request)
        ref, = self.fixture.open_shifts
        self.fixture.claims["claim"] = {
            "id": "claim", "openShiftId": ref, "senderUserId": LOOPBACK_USERS["RN-01"], "state": "approved",
        }
        self.fixture.shifts["RN-01"] = shift("RN-01", LOOPBACK_USERS["RN-01"])
        evidence, result = self.read()
        self.checks.expect_open_shift(evidence, request, "pending")
        gap, = result.revised_gaps
        self.assertEqual((gap.starts_at, gap.ends_at, gap.staff_minutes), (at(9, 10), at(9, 20), 10))
        self.assertEqual(evidence.published, baseline.published)

    def test_published_float_can_cover_more_than_the_requested_window(self):
        baseline, _ = self.read()
        del self.fixture.shifts["callout"]
        request = self.request()
        self.adapter.post_open_shift(request)
        ref, = self.fixture.open_shifts
        self.fixture.claims["claim"] = {
            "id": "claim", "openShiftId": ref, "senderUserId": FLOAT, "state": "approved",
        }
        replacement = shift("float", FLOAT)
        replacement["sharedShift"].update(startDateTime=at(9, 11).isoformat(), endDateTime=at(9, 25).isoformat())
        self.fixture.shifts["float"] = replacement
        evidence, _ = self.read()
        self.checks.expect_open_shift(evidence, request, "pending")

        replacement["sharedShift"]["startDateTime"] = at(9, 5).isoformat()
        evidence, result = self.read()
        self.checks.expect_open_shift(evidence, request, "confirmed")
        self.assertEqual(result.revised_gaps, ())
        self.assertEqual(evidence.published, baseline.published)

    def test_republished_float_with_the_same_shift_id_confirms_only_after_its_hours_change(self):
        float_shift = shift("float", FLOAT)
        float_shift["sharedShift"].update(startDateTime=at(9, 0).isoformat(), endDateTime=at(9, 5).isoformat())
        self.fixture.shifts["float"] = float_shift
        baseline, _ = self.read()
        del self.fixture.shifts["callout"]
        request = self.request()
        self.adapter.post_open_shift(request)
        ref, = self.fixture.open_shifts
        self.fixture.claims["claim"] = {
            "id": "claim", "openShiftId": ref, "senderUserId": FLOAT, "state": "approved",
        }
        evidence, _ = self.read()
        self.checks.expect_open_shift(evidence, request, "pending")

        float_shift["sharedShift"].update(startDateTime=at(9, 10).isoformat(), endDateTime=at(9, 20).isoformat())
        evidence, result = self.read()
        self.checks.expect_open_shift(evidence, request, "confirmed")
        self.assertEqual(result.revised_gaps, ())
        self.assertEqual(evidence.published, baseline.published)

    def test_team_timecard_is_credited_once_across_sites(self):
        second_group = "TAG-other-site"
        second_roster = replace(self.roster, series="other", location="Other", scheduling_group_id=second_group)
        second_adapter = self.make_adapter(roster=second_roster, history="other.sqlite3")
        del self.fixture.shifts["callout"]
        self.fixture.shifts["first"]["sharedShift"]["endDateTime"] = at(9, 15).isoformat()
        second = shift("second-site", ORIGINAL)
        second["schedulingGroupId"] = second_group
        second["sharedShift"]["startDateTime"] = at(9, 15).isoformat()
        self.fixture.shifts["second-site"] = second
        self.fixture.cards["traveling"] = card("traveling", ORIGINAL, at(9, 10), confirmed="manager")

        def attendance(adapter, series):
            result = adapter.get_staffing(series).attendance
            return [(row.location, row.window) for row in result.worked_intervals], result.unresolved_exceptions

        self.assertEqual(attendance(self.adapter, self.roster.series),
                         ([("Denver", TimeWindow(at(9, 10), at(9, 15)))], ()))
        self.assertEqual(attendance(second_adapter, second_roster.series),
                         ([("Other", TimeWindow(at(9, 15), at(9, 20)))], ()))

        # A competing published assignment must not be double-counted, even after roster removal.
        second["sharedShift"]["startDateTime"] = at(9, 14).isoformat()
        self.assertEqual(attendance(self.adapter, self.roster.series),
                         ([("Denver", TimeWindow(at(9, 10), at(9, 14)))], ("timeCard/traveling",)))
        self.assertEqual(attendance(second_adapter, second_roster.series),
                         ([("Other", TimeWindow(at(9, 15), at(9, 20)))], ("timeCard/traveling",)))
        del self.fixture.shifts["second-site"]
        self.assertEqual(attendance(self.make_adapter(), self.roster.series),
                         ([("Denver", TimeWindow(at(9, 10), at(9, 14)))], ("timeCard/traveling",)))

    def test_raw_punches_are_reported_only_at_the_attributed_site(self):
        other_group = "TAG-other-site"
        other_roster = replace(self.roster, series="other", location="Other", scheduling_group_id=other_group)
        other = self.make_adapter(roster=other_roster, history="other.sqlite3")
        self.fixture.shifts["first"]["sharedShift"].update(
            startDateTime=at(9, 0).isoformat(), endDateTime=at(9, 10).isoformat(),
        )
        remote_shift = shift("other", ORIGINAL)
        remote_shift["schedulingGroupId"] = other_group
        self.fixture.shifts["other"] = remote_shift
        self.fixture.cards["visit-other"] = card("visit-other", ORIGINAL, at(9, 10))

        def references(adapter, window=PERIOD):
            message = adapter.get_clock_events(window)
            validate_provider_message(self.checks.validator, message)
            return [entry["reference"] for entry in message["data"]["records"]]

        self.assertEqual(references(self.adapter), [])
        self.assertEqual(references(other), ["timeCard/visit-other/in", "timeCard/visit-other/out"])
        self.assertEqual(references(other, TimeWindow(at(9, 20), at(9, 30))), ["timeCard/visit-other/out"])

        self.fixture.shifts["first"]["sharedShift"]["endDateTime"] = at(9, 11).isoformat()
        self.assertEqual(references(self.adapter), [])
        self.assertEqual(references(other), ["timeCard/visit-other/out"])

    def test_slow_provider_page_does_not_hold_the_writer_or_commit_a_stale_roster(self):
        self.read()
        entered, release = Event(), Event()
        self.fixture.pause_timecards = (entered, release)
        self.fixture.cards = {
            "first-card": card("first-card", ORIGINAL, at(9, 10), confirmed="manager"),
            "callout-card": card("callout-card", CALLOUT, at(9, 10), confirmed="manager"),
        }
        self.fixture.shifts["outside"] = shift("outside", FLOAT)
        self.fixture.shifts["outside"]["sharedShift"].update(
            startDateTime=at(8, 0).isoformat(), endDateTime=at(8, 30).isoformat(),
        )
        writer = self.make_adapter()
        with ThreadPoolExecutor(max_workers=3) as pool:
            old = pool.submit(self.adapter.get_staffing, self.roster.series)
            try:
                self.assertTrue(entered.wait(3), "poll did not reach the second timecard page")
                request = self.request()
                pool.submit(writer.post_open_shift, request).result(timeout=3)
                self.assertEqual(len(self.fixture.posts), 1)
                self.fixture.pause_timecards = None
                del self.fixture.shifts["callout"]
                newer = pool.submit(writer.get_staffing, self.roster.series).result(timeout=3)
                self.assertEqual(len(newer.current.assignments), 1)
            finally:
                release.set()
            with self.assertRaisesRegex(TeamsShiftsError, "more recent"):
                old.result(timeout=3)

        evidence, _ = self.read()
        self.assertEqual(evidence.current, newer.current)
        self.assertTrue(any("$skiptoken" in parse_qs(urlsplit(query).query)
                            for query in self.fixture.queries if urlsplit(query).path.endswith("/shifts")))

    def test_manager_confirmed_attendance_survives_removal_from_roster(self):
        baseline, _ = self.read()
        del self.fixture.shifts["callout"]
        intermediate = shift("float", FLOAT)
        intermediate["sharedShift"].update(startDateTime=at(9, 13).isoformat(), endDateTime=at(9, 15).isoformat())
        self.fixture.shifts["float"] = intermediate
        self.read()
        del self.fixture.shifts["float"]

        self.fixture.cards["first-card"] = card("first-card", ORIGINAL, at(9, 10), confirmed="manager")
        removed = card("callout-card", CALLOUT, at(9, 10), confirmed="manager")
        removed["clockOutEvent"]["dateTime"] = at(9, 13).isoformat()
        self.fixture.cards["callout-card"] = removed
        float_card = card("float-card", FLOAT, at(9, 13), confirmed="manager")
        float_card["clockOutEvent"]["dateTime"] = at(9, 15).isoformat()
        self.fixture.cards["float-card"] = float_card

        self.adapter = self.make_adapter()
        evidence, result = self.read()
        self.assertEqual(evidence.published, baseline.published)
        self.assertEqual([row.staff_id for row in evidence.current.assignments], ["RN-01"])
        self.assertCountEqual(
            [(row.staff_id, row.window) for row in evidence.attendance.worked_intervals],
            [("RN-01", PROCEDURE), ("RN-02", TimeWindow(at(9, 10), at(9, 13))),
             ("RN-03", TimeWindow(at(9, 13), at(9, 15)))],
        )
        self.assertEqual(evidence.attendance.unresolved_exceptions, ())
        gap, = result.approved_attendance_gaps
        self.assertEqual((gap.starts_at, gap.ends_at, gap.headcount, gap.staff_minutes), (at(9, 15), at(9, 20), 1, 5))
        self.assertEqual({row.staff_id: row.staff_minutes for row in result.revised_to_actual},
                         {"RN-02": 3, "RN-03": 2})

    def test_open_shift_retries_after_token_failure_without_a_duplicate(self):
        self.read()
        del self.fixture.shifts["callout"]
        for unavailable in ("", RuntimeError("token refresh failed")):
            with self.subTest(failure=type(unavailable).__name__):
                request = self.request()
                previous = len(self.fixture.posts)
                self.fixture.bearer_token = "TEST_TEAMS_SHIFTS"
                refreshed = "REFRESHED_TEAMS_SHIFTS"
                tokens = iter((self.fixture.bearer_token, unavailable))

                def supply_token():
                    value = next(tokens, refreshed)
                    if isinstance(value, Exception):
                        raise value
                    return value

                self.client = TeamsShiftsClient(
                    TEAM, supply_token, origin=f"http://127.0.0.1:{self.server.server_port}",
                )
                with self.assertRaises(TeamsShiftsError):
                    self.make_adapter().post_open_shift(request)
                self.assertEqual(len(self.fixture.posts), previous)
                self.assertEqual(len(self.fixture.open_shifts), previous)

                self.fixture.bearer_token = refreshed
                self.make_adapter().post_open_shift(request)
                self.make_adapter().post_open_shift(request)
                self.assertEqual(len(self.fixture.posts), previous + 1)
                self.assertEqual(len(self.fixture.open_shifts), previous + 1)

    def test_open_shift_retries_after_throttling_without_a_duplicate(self):
        self.read()
        request = self.request()
        self.fixture.throttle_next_create = True
        with self.assertRaises(TeamsShiftsHTTPError) as raised:
            self.adapter.post_open_shift(request)
        self.assertEqual(raised.exception.status, 429)
        self.assertEqual(len(self.fixture.posts), 1)
        self.assertEqual(self.fixture.open_shifts, {})

        self.make_adapter().post_open_shift(request)
        self.make_adapter().post_open_shift(request)

        self.assertEqual(len(self.fixture.posts), 2)
        self.assertEqual(self.fixture.posts[0], self.fixture.posts[1])
        self.assertEqual(len(self.fixture.open_shifts), 1)
        evidence, _ = self.read()
        self.checks.expect_open_shift(evidence, request, "pending")

    def test_open_shift_recovers_a_lost_post_acknowledgment(self):
        self.read()
        request = self.request()
        self.fixture.drop_create_reply = True
        with self.assertRaisesRegex(TeamsShiftsError, "Could not reach"):
            self.adapter.post_open_shift(request)
        self.make_adapter().post_open_shift(request)
        self.assertEqual(len(self.fixture.posts), 1)
        evidence, _ = self.read()
        self.checks.expect_open_shift(evidence, request, "pending")

    def test_partial_reconciliation_flags_a_scheduled_worker_without_a_timecard(self):
        self.fixture.cards["first-card"] = card("first-card", ORIGINAL, at(9, 10), confirmed="manager")
        _, partial = self.read()
        self.assertEqual([row.staff_id for row in partial.attendance.worked_intervals], ["RN-01"])
        self.assertEqual(partial.attendance.unresolved_exceptions, ("shift/callout",))

        self.fixture.cards["callout-card"] = card("callout-card", CALLOUT, at(9, 12))
        _, pending = self.read()
        self.assertEqual(pending.attendance.unresolved_exceptions, ("timeCard/callout-card",))

        self.fixture.cards["callout-card"]["confirmedBy"] = "manager"
        _, reconciled = self.read()
        self.assertEqual(reconciled.attendance.unresolved_exceptions, ())
        gap, = reconciled.approved_attendance_gaps
        self.assertEqual((gap.starts_at, gap.ends_at, gap.staff_minutes), (at(9, 10), at(9, 12), 2))

    def test_manager_confirmed_zero_coverage_reports_the_full_shortfall(self):
        self.read()
        clock_break = {"start": {"dateTime": at(9, 0).isoformat()}, "end": {"dateTime": at(9, 30).isoformat()}}
        for ref, worker in (("first", ORIGINAL), ("callout", CALLOUT)):
            timecard = card(ref, worker, at(8, 55), confirmed="manager", breaks=(clock_break,))
            timecard["clockOutEvent"]["dateTime"] = at(9, 35).isoformat()
            self.fixture.cards[ref] = timecard

        evidence, result = self.read()
        self.assertIsNotNone(evidence.attendance)
        self.assertEqual(evidence.attendance.worked_intervals, ())
        self.assertEqual(evidence.attendance.unresolved_exceptions, ())
        gap, = result.approved_attendance_gaps
        self.assertEqual((gap.starts_at, gap.ends_at, gap.headcount, gap.staff_minutes), (at(9, 10), at(9, 20), 2, 20))

    def test_manager_confirmed_break_leaves_a_coverage_gap(self):
        self.read()
        clock_break = {"start": {"dateTime": at(9, 14).isoformat()}, "end": {"dateTime": at(9, 16).isoformat()}}
        self.fixture.cards["first-card"] = card(
            "first-card", ORIGINAL, at(9, 10), confirmed="manager", breaks=(clock_break,),
        )
        self.fixture.cards["callout-card"] = card("callout-card", CALLOUT, at(9, 10), confirmed="manager")
        _, result = self.read()
        gap, = result.approved_attendance_gaps
        self.assertEqual((gap.starts_at, gap.ends_at, gap.staff_minutes), (at(9, 14), at(9, 16), 2))

    def test_republishing_the_remaining_rn_does_not_fill_the_callout(self):
        baseline, _ = self.read()
        del self.fixture.shifts["callout"]
        _, called_out = self.read()
        gap, = called_out.revised_gaps
        self.assertEqual((gap.staff_minutes, gap.booking_ids), (10, ("procedure-1", "procedure-2")))
        request = self.request()
        self.adapter.post_open_shift(request)
        ref, = self.fixture.open_shifts
        self.fixture.claims["claim"] = {
            "id": "claim", "openShiftId": ref, "senderUserId": ORIGINAL, "state": "approved",
        }
        first = shift("first", ORIGINAL)
        longer = shift("first", ORIGINAL)
        longer["sharedShift"]["startDateTime"] = at(9, 5).isoformat()
        copied = shift("copy", ORIGINAL)
        for shifts in ({"first": first, "copy": copied}, {"copy": copied}, {"first": longer}):
            with self.subTest(shifts=list(shifts)):
                self.fixture.shifts = shifts
                self.adapter = self.make_adapter()
                evidence, result = self.read()
                self.assertEqual(result.revised_gaps, (gap,))
                self.checks.expect_open_shift(evidence, request, "pending")
                self.assertEqual(evidence.coverage_links, ())

        self.fixture.claims["float"] = {
            "id": "float", "openShiftId": ref, "senderUserId": FLOAT, "state": "approved",
        }
        self.fixture.shifts["float"] = shift("float", FLOAT)
        evidence, result = self.read()
        self.checks.expect_open_shift(evidence, request, "confirmed")
        self.assertEqual([row.staff_id for _, row in evidence.coverage_links], ["RN-03"])
        self.assertEqual(result.revised_gaps, ())
        self.assertEqual(evidence.published, baseline.published)

    def test_combining_existing_shifts_only_counts_when_the_worker_gains_coverage(self):
        self.fixture.shifts["first"]["sharedShift"]["endDateTime"] = at(9, 15).isoformat()
        self.fixture.shifts["later"] = shift("later", ORIGINAL)
        self.fixture.shifts["later"]["sharedShift"]["startDateTime"] = at(9, 15).isoformat()
        baseline, _ = self.read()
        del self.fixture.shifts["callout"]
        original = self.request()
        self.adapter.post_open_shift(original)
        ref, = self.fixture.open_shifts
        self.fixture.claims["original"] = {
            "id": "original", "openShiftId": ref, "senderUserId": ORIGINAL, "state": "approved",
        }
        self.fixture.shifts = {"combined": shift("combined", ORIGINAL)}
        evidence, result = self.read()
        self.assertEqual(sum(gap.staff_minutes for gap in result.revised_gaps), 10)
        self.checks.expect_open_shift(evidence, original, "pending")

        # A later request sees a real gap in the float's original schedule.
        self.fixture.shifts["earlier"] = shift("earlier", FLOAT)
        self.fixture.shifts["earlier"]["sharedShift"]["endDateTime"] = at(9, 14).isoformat()
        self.fixture.shifts["later"] = shift("later", FLOAT)
        self.fixture.shifts["later"]["sharedShift"]["startDateTime"] = at(9, 15).isoformat()
        replacement = self.request()
        self.adapter.post_open_shift(replacement)
        other, = set(self.fixture.open_shifts) - {ref}
        self.fixture.claims["float"] = {
            "id": "float", "openShiftId": other, "senderUserId": FLOAT, "state": "approved",
        }
        del self.fixture.shifts["later"]
        self.fixture.shifts["earlier"] = shift("earlier", FLOAT)
        self.adapter = self.make_adapter()
        evidence, result = self.read()
        self.checks.expect_open_shift(evidence, original, "pending")
        self.checks.expect_open_shift(evidence, replacement, "confirmed")
        self.assertEqual(result.revised_gaps, ())
        self.assertEqual(evidence.published, baseline.published)

    def test_legacy_shift_ids_alone_cannot_prove_an_additional_rn(self):
        self.read()
        del self.fixture.shifts["callout"]
        request = self.request()
        self.adapter.post_open_shift(request)
        ref, = self.fixture.open_shifts
        # Earlier releases stored only the IDs of the shifts at posting.
        with closing(sqlite3.connect(Path(self.temp) / "roster.sqlite3")) as db, db:
            db.execute("UPDATE coverage_request SET existing_shifts = ?", (json.dumps(["first"]),))
        self.fixture.shifts = {"copy": shift("copy", ORIGINAL)}
        self.fixture.claims["claim"] = {
            "id": "claim", "openShiftId": ref, "senderUserId": ORIGINAL, "state": "approved",
        }
        self.adapter = self.make_adapter()
        self.adapter.post_open_shift(request)
        evidence, result = self.read()
        self.checks.expect_open_shift(evidence, request, "pending")
        self.assertEqual(result.revised_gaps[0].staff_minutes, 10)
        self.assertEqual(len(self.fixture.posts), 1)

    def test_empty_legacy_schedule_can_still_confirm_a_published_float(self):
        self.read()
        self.fixture.shifts.clear()
        request = self.request()
        self.adapter.post_open_shift(request)
        ref, = self.fixture.open_shifts
        with closing(sqlite3.connect(Path(self.temp) / "roster.sqlite3")) as db, db:
            db.execute("UPDATE coverage_request SET existing_shifts = '[]'")
        self.fixture.claims["float"] = {
            "id": "float", "openShiftId": ref, "senderUserId": FLOAT, "state": "approved",
        }
        self.fixture.shifts["float"] = shift("float", FLOAT)
        evidence, result = self.read()
        self.checks.expect_open_shift(evidence, request, "confirmed")
        self.assertEqual(result.revised_gaps[0].staff_minutes, 10)

    def test_one_published_assignment_cannot_confirm_two_claimed_requests(self):
        self.read()
        requests = (self.request(), self.request())
        for request in requests:
            self.adapter.post_open_shift(request)
        for ref in self.fixture.open_shifts:
            self.fixture.claims[ref] = {
                "id": ref, "openShiftId": ref, "senderUserId": FLOAT, "state": "approved",
            }
        del self.fixture.shifts["callout"]
        self.fixture.shifts["float"] = shift("float", FLOAT)
        evidence, _ = self.read()
        for request in requests:
            self.checks.expect_open_shift(evidence, request, "pending")
