"""Run the T-13 acceptance fixture against the private Opensoft QA schedule."""

import json
import time
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.error import HTTPError
from urllib.parse import quote
from urllib.request import Request
from unittest import TestCase
from uuid import uuid4

from open_practice.qa_staffing_bookings import FLOAT_DELAY, local_time, rehearsal_date, rehearsal_period
from open_practice.session_desk_staffing import SCHEDULE_ZONE
from open_practice.staff_schedule_provider import OpenShiftRequest
from open_practice.staffing_demand import summarize_demand
from open_practice.staffing_variance import TimeWindow, compare_staffing
from open_practice.teams_shifts_adapter import TeamsShiftsAdapter, TeamsShiftsRoster, TeamsShiftsWorker
from open_practice.teams_shifts_client import TeamsShiftsClient
from open_practice.tests.qa_staffing import T13_STAFFING, load_qa_run
from open_practice.tests.staff_provider_conformance import StaffingConformance, validate_provider_message


def graph_write(opener, graph_schedule, token, path, body=None):
    headers = {"Accept": "application/json", "Authorization": f"Bearer {token}"}
    data = None
    if body is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(body).encode()
    url = graph_schedule + "/" + path
    try:
        with opener.open(Request(url, data=data, headers=headers, method="POST"), timeout=25) as response:
            raw = response.read()
            return json.loads(raw) if raw else {}
    except HTTPError as error:
        with error:
            try:
                details = json.load(error).get("error", {})
            except (ValueError, AttributeError):
                details = {}
            code = details.get("code", "unknown")
            request_id = error.headers.get("request-id", "unavailable")
            raise RuntimeError(f"Graph {path} failed with HTTP {error.code} {code}, request {request_id}.") from None


def wait_read(label, get, ready, timeout=40):
    deadline = time.monotonic() + timeout
    while True:
        result = get()
        if ready(result):
            return result
        if time.monotonic() >= deadline:
            raise AssertionError(f"Microsoft Graph did not expose {label} within {timeout} seconds.")
        time.sleep(2)


def _available_interval(interval, occupied, now):
    today = now.astimezone(SCHEDULE_ZONE).date()
    candidates = [interval]
    candidates.extend(rehearsal_date(interval, today - timedelta(days=days_ago)) for days_ago in range(1, 31))
    for candidate in candidates:
        if candidate is None:
            continue
        period = rehearsal_period(candidate)
        if period.ends_at <= now and not any(
                start < period.ends_at and (end is None or period.starts_at < end) for start, end in occupied):
            return candidate, period
    raise RuntimeError("No unused Teams QA window was available in the last 30 days.")


def run(settings, tokens, *, contracts_dir, progress, interval):
    """Rehearse the saved booking demand against the dedicated Teams QA schedule."""
    with TemporaryDirectory(prefix="practice-t13-") as history:
        return _run(settings, tokens, contracts_dir, history, progress, interval)


def _run(settings, tokens, contracts_dir, history, progress, interval):
    team, group_id = settings["team"], settings["group"]
    users = settings["workers"]
    original, callout, float_user = (users[staff] for staff in ("RN-01", "RN-02", "RN-03"))
    manager, float_token = (tokens[role] for role in ("manager", "float"))
    graph_schedule = f"https://graph.microsoft.com/v1.0/teams/{team}/schedule"
    staffing = load_qa_run(T13_STAFFING)
    scheduled = {users[staff_id] for staff_id, row in staffing.items() if row.assignment == "scheduled"}
    floats = {users[staff_id] for staff_id, row in staffing.items() if row.assignment == "float"}
    if scheduled != {original, callout} or floats != {float_user}:
        raise RuntimeError("Live T-13 needs both original RNs scheduled and the designated float available.")
    workers = {users[staff_id]: TeamsShiftsWorker(staff_id, row.role, row.specialty)
               for staff_id, row in staffing.items()}
    client = TeamsShiftsClient(team, lambda: manager, timeout=12)
    schedule = client._request(graph_schedule)
    group = client._request(f"{graph_schedule}/schedulingGroups/{group_id}")
    if (schedule.get("enabled") is not True or schedule.get("timeClockEnabled") is not True
            or schedule.get("openShiftsEnabled") is not True or group.get("displayName") != "Procedure RNs"
            or set(group.get("userIds") or ()) != set(workers)):
        raise RuntimeError("The configured QA schedule or synthetic RN group is unavailable.")

    occupied = []
    for collection, parts in (
        ("shifts", ("draftShift", "sharedShift")),
        ("openShifts", ("draftOpenShift", "sharedOpenShift")),
        ("timeCards", ()),
    ):
        for row in client.rows(collection).values():
            if parts:
                windows = [(row[key]["startDateTime"], row[key]["endDateTime"]) for key in parts if row.get(key)]
            elif row.get("clockInEvent"):
                windows = [(row["clockInEvent"]["dateTime"], (row.get("clockOutEvent") or {}).get("dateTime"))]
            else:
                windows = []
            occupied.extend((datetime.fromisoformat(start), datetime.fromisoformat(end) if end else None)
                            for start, end in windows)

    interval, period = _available_interval(interval, occupied, datetime.now(SCHEDULE_ZONE))
    fixture_date = interval.starts_at.astimezone(SCHEDULE_ZONE).date()
    procedure = TimeWindow(interval.starts_at, interval.ends_at)
    late_arrival = procedure.starts_at + FLOAT_DELAY
    run_id = uuid4().hex

    def evidence(stage, **data):
        progress(stage=stage, **data)
    progress(stage="live_preflight", fixture_date=str(fixture_date))
    roster = TeamsShiftsRoster(run_id, interval.location, group_id, period)
    adapter = TeamsShiftsAdapter(client, roster, workers=workers, history_path=Path(history) / "published.sqlite3")
    test = TestCase()
    checks = StaffingConformance(test, roster.series, contracts_dir)
    demand = [interval]
    summary, = summarize_demand(demand, period.starts_at, period.ends_at)
    test.assertEqual((summary.peak_headcount, summary.staff_minutes), (2, 20))

    def write(path, body=None, actor=manager):
        return graph_write(client._opener, graph_schedule, actor, path, body)

    def share():
        write("share", {"notifyTeam": False, "startDateTime": period.starts_at.isoformat(),
                        "endDateTime": period.ends_at.isoformat()})

    def published_users():
        shifts, _ = adapter._published_schedule()
        return {uid for uid, _ in shifts.values()}

    def read():
        observation = checks.read(adapter)
        report = compare_staffing(demand, observation.published, period=period,
                                  revisions=observation.revisions, attendance=observation.attendance)
        return observation, report

    template = {"displayName": "T-13 procedure RN", "notes": f"openPractice QA synthetic {run_id}",
                "startDateTime": procedure.starts_at.isoformat(), "endDateTime": procedure.ends_at.isoformat(),
                "theme": "blue", "activities": []}
    shift_refs = {}
    for actor in (original, callout):
        shift_refs[actor] = write("shifts", {"userId": actor, "schedulingGroupId": group_id,
                                          "draftShift": template, "sharedShift": None})["id"]
        evidence("fixture_shift_created", staff=workers[actor].staff_id, id=shift_refs[actor])
    share()
    wait_read("both baseline shifts", published_users, lambda ids: ids == {original, callout})
    baseline, initial = read()
    test.assertEqual(initial.published_gaps, ())
    test.assertCountEqual([row.staff_id for row in baseline.published.assignments], ("RN-01", "RN-02"))
    evidence("published_baseline", simultaneous_rns=2, rn_minutes=20, reference=baseline.published.reference)

    write(f"shifts/{quote(shift_refs[callout], safe='')}/stageForDeletion")
    share()
    wait_read("the published callout change", published_users, lambda ids: ids == {original})
    _, callout_report = read()
    shortage, = callout_report.revised_gaps
    test.assertEqual((shortage.starts_at, shortage.ends_at, shortage.headcount, shortage.staff_minutes, shortage.booking_ids),
                     (procedure.starts_at, procedure.ends_at, 1, 10, interval.booking_ids))
    evidence("callout_gap", start=local_time(shortage.starts_at), end=local_time(shortage.ends_at),
             rn_minutes=shortage.staff_minutes)

    request = OpenShiftRequest(run_id, interval.location, interval.role, interval.qualification, procedure, 1)
    adapter.post_open_shift(request)
    open_shift_id, = [key for key, row in client.rows("openShifts").items()
                      if (row.get("draftOpenShift") or row.get("sharedOpenShift") or {}).get("notes")
                      == "openPractice coverage " + run_id]
    before_share, report = read()
    checks.expect_open_shift(before_share, request, "pending")
    test.assertEqual(report.revised_gaps, (shortage,))
    evidence("pending_draft", open_shift=open_shift_id)
    share()

    def fetch_shared_open():
        return client.rows("openShifts").get(open_shift_id, {}).get("sharedOpenShift")

    wait_read("the published open slot", fetch_shared_open, bool)
    claim_id = write("openShiftChangeRequests", {"senderUserId": float_user, "openShiftId": open_shift_id,
                                                "senderMessage": "Synthetic T-13 coverage request."}, actor=float_token)["id"]

    def fetch_claim():
        return client.rows("openShiftChangeRequests").get(claim_id, {})

    wait_read("the float claim", fetch_claim, lambda row: row.get("senderUserId") == float_user)
    claimed, report = read()
    checks.expect_open_shift(claimed, request, "pending")
    test.assertEqual(report.revised_gaps, (shortage,))
    test.assertNotIn(float_user, published_users())
    evidence("pending_float_claim", claim=claim_id)

    write(f"openShiftChangeRequests/{quote(claim_id, safe='')}/approve", {"message": "Synthetic T-13 approval."})
    wait_read("the approved claim", fetch_claim, lambda row: row.get("state") == "approved")
    if float_user not in published_users():
        approved_draft, report = read()
        if approved_draft.open_shift_message(request)["data"]["status"] == "pending":
            test.assertEqual(report.revised_gaps, (shortage,))
            evidence("pending_approved_unpublished")
            share()
    wait_read("the published float assignment", published_users, lambda ids: ids == {original, float_user})
    assigned, report = read()
    checks.expect_open_shift(assigned, request, "confirmed")
    test.assertEqual(report.revised_gaps, ())
    test.assertEqual(assigned.published, baseline.published)
    evidence("confirmed_published_float", planned_shortfall_rn_minutes=0)

    cards = {}
    for actor, start in ((original, procedure.starts_at), (float_user, late_arrival)):
        card = write("timeCards", {"userId": actor,
                                   "clockInEvent": {"dateTime": start.isoformat(), "isAtApprovedLocation": True},
                                   "clockOutEvent": {"dateTime": procedure.ends_at.isoformat(), "isAtApprovedLocation": True}})
        cards[actor] = card["id"]
        evidence("fixture_timecard_created", staff=workers[actor].staff_id, id=card["id"])
    unconfirmed, _ = read()
    test.assertIsNone(unconfirmed.attendance)
    clock_events = adapter.get_clock_events(period)
    validate_provider_message(checks.validator, clock_events)
    test.assertTrue(any(row["staff_id"] == "RN-03" and row["direction"] == "in"
                        and datetime.fromisoformat(row["at"]) == late_arrival
                        for row in clock_events["data"]["records"]))

    for card_id in cards.values():
        write(f"timeCards/{quote(card_id, safe='')}/confirm")
    wait_read("manager-confirmed timecards", lambda: client.rows("timeCards"),
              lambda rows: all(rows.get(key, {}).get("confirmedBy") == "manager" for key in cards.values()))
    approved, report = read()
    gap, = report.approved_attendance_gaps
    test.assertEqual((gap.starts_at, gap.ends_at, gap.headcount, gap.staff_minutes),
                     (procedure.starts_at, late_arrival, 1, 2))
    test.assertEqual(approved.attendance.unresolved_exceptions, ())
    test.assertEqual(approved.published, baseline.published)
    test.assertEqual(report.revised_gaps, ())
    actual_start = local_time(gap.starts_at)
    actual_end = local_time(gap.ends_at)
    return {"stage": "PASS", "fixture_date": str(fixture_date), "arrival": actual_end,
            "actual_gap_start": actual_start, "actual_gap_end": actual_end,
            "actual_rn_minutes_short": gap.staff_minutes}
