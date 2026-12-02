"""Read TimeTrex Community schedule and supervisor-approved punch evidence."""

import json
import re
from collections import defaultdict
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from http.client import HTTPException
from urllib.error import HTTPError
from urllib.parse import urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener
from uuid import UUID

from open_practice.feed_deadline import FeedDeadline
from open_practice.staff_schedule_provider import StaffScheduleEvidence
from open_practice.staffing_variance import (
    ApprovedAttendance, StaffingAssignment, TimeWindow, overlapping_assignment_references,
)


_MAX_ROWS = 500
_BODY_LIMIT = 4 * 1024 * 1024
_ZERO = str(UUID(int=0))
_USER = "User", "id company_id"
_SCHEDULE = "Schedule", "id user_id status_id branch_id start_time_stamp end_time_stamp"
_PUNCH = "Punch", "id user_id branch_id pay_period_id punch_control_id type_id status_id transfer time_stamp created_date updated_date"
_TOTAL = (
    "UserDateTotal",
    "id user_id branch_id pay_period_id punch_control_id object_type_id override "
    "start_time_stamp end_time_stamp total_time created_date updated_date",
)
_VERIFY = "PayPeriodTimeSheetVerify", "id user_id pay_period_id status_id authorized start_date end_date created_date updated_date"
_AUTH = "Authorization", "id object_type_id object_id authorized created_by_id created_date updated_date"


class TimeTrexError(RuntimeError):
    """TimeTrex evidence is unavailable or inconsistent."""


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _id(value):
    if not isinstance(value, str) or str(UUID(value)) != value or value == _ZERO:
        raise ValueError("Expected a TimeTrex record UUID.")
    return value


def _number(value):
    if type(value) is int and value >= 0:
        return value
    if isinstance(value, str) and re.fullmatch(r"[0-9]{1,16}", value):
        return int(value)
    raise ValueError("Expected a nonnegative TimeTrex integer.")


def _flag(value):
    if type(value) is bool:
        return value
    flag = _number(value)
    if flag not in (0, 1):
        raise ValueError("Expected a TimeTrex boolean.")
    return flag == 1


def _instant(value):
    # TimeTrex formats dates using the API user's date, time and zone preferences.
    if not isinstance(value, str) or not re.fullmatch(
        r"[0-9]{4}-[0-9]{2}-[0-9]{2} [0-9]{1,2}:[0-9]{2}:[0-9]{2} UTC", value,
    ):
        raise ValueError("Configure the TimeTrex API user for Y-m-d, G:i:s T and UTC.")
    return datetime.strptime(value, "%Y-%m-%d %H:%M:%S UTC").replace(tzinfo=timezone.utc)


def _changed_at(row):
    return _instant(row["updated_date"] or row["created_date"])


@dataclass(frozen=True)
class TimeTrexWorker:
    staff_id: str
    role: str
    qualification: str

    def __post_init__(self):
        if any(not isinstance(value, str) or not value.strip()
               for value in (self.staff_id, self.role, self.qualification)):
            raise ValueError("Map TimeTrex employees to staff IDs, roles and qualifications.")


class TimeTrexAdapter:
    """Read one TimeTrex company and pay period with a configured workforce and site."""

    def __init__(
        self, endpoint: str, *, session_provider: Callable[[], str], company_id: str | int,
        pay_period_id: str, roster_series: str, location: str, window: TimeWindow,
        workers: Mapping[str, TimeTrexWorker], branches: Mapping[str, str], timeout: float = 20,
    ):
        url = urlsplit(endpoint)
        loopback = url.scheme == "http" and url.hostname in {"127.0.0.1", "localhost", "::1"}
        if (not (url.scheme == "https" or loopback) or not url.hostname or url.username or url.password
                or not url.path.endswith("/api/json/api.php") or url.query or url.fragment
                or endpoint != f"{url.scheme}://{url.netloc}{url.path}"):
            raise ValueError("Use the TimeTrex JSON endpoint on HTTPS or a loopback test server.")
        if not callable(session_provider) or type(timeout) not in (int, float) or not 0 < timeout <= 86_400:
            raise ValueError("Configure a TimeTrex session supplier and a finite positive timeout.")
        if (not isinstance(window, TimeWindow)
                or any(not isinstance(value, str) or not value.strip() for value in (roster_series, location))):
            raise ValueError("Configure a TimeTrex reporting window, roster series and site.")
        self._workers = {_id(key): worker for key, worker in workers.items()}
        if (not self._workers or any(not isinstance(worker, TimeTrexWorker) for worker in self._workers.values())
                or len({worker.staff_id for worker in self._workers.values()}) != len(self._workers)):
            raise ValueError("Map distinct TimeTrex employees to distinct workforce references.")
        self._branches = {_id(key): value for key, value in branches.items()}
        if (location not in self._branches.values()
                or any(not isinstance(site, str) or not site.strip() for site in self._branches.values())):
            raise ValueError("Map TimeTrex branches to their openPractice sites.")
        self._endpoint, self._session_provider = endpoint, session_provider
        self._company = self._company_id(company_id)
        self._period, self._series, self._site, self._window = _id(pay_period_id), roster_series, location, window
        self._deadline = FeedDeadline(timeout, TimeTrexError, "TimeTrex")
        self._opener = build_opener(_NoRedirect)

    @staticmethod
    def _company_id(value):
        if type(value) is int or (isinstance(value, str) and value.isascii() and value.isdecimal()):
            number = _number(value)
            if number:
                return str(number)
        return _id(value)

    def _run(self, read):
        def operation(deadline):
            try:
                session = self._session_provider()
            except Exception:
                raise TimeTrexError("The TimeTrex API session is unavailable.") from None
            if not isinstance(session, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,256}", session):
                raise TimeTrexError("The TimeTrex API session is unavailable.")
            try:
                return read(deadline, session)
            except (KeyError, TypeError, AttributeError, ValueError, RecursionError, OverflowError):
                raise TimeTrexError("TimeTrex returned invalid or inconsistent staffing data.") from None

        return self._deadline.run(operation)

    def _rows(self, resource, filters, deadline, session):
        model, columns = resource
        query = urlencode({"Class": "API" + model, "Method": "get" + model, "v": 2})
        args = [{"filter_data": filters, "filter_columns": dict.fromkeys(columns.split(), True),
                 "filter_items_per_page": _MAX_ROWS, "filter_page": 1}]
        request = Request(f"{self._endpoint}?{query}", data=urlencode({"json": json.dumps(args)}).encode(),
                          headers={"Cookie": f"SessionID={session}", "Referer": self._endpoint,
                                   "Accept": "application/json", "Content-Type": "application/x-www-form-urlencoded"})
        try:
            with self._opener.open(request, timeout=self._deadline.remaining(deadline)) as response:
                if response.status != 200:
                    raise TimeTrexError("TimeTrex returned an unexpected HTTP response.")
                body = bytearray()
                while len(body) <= _BODY_LIMIT:
                    self._deadline.remaining(deadline)
                    chunk = response.read1(min(64 * 1024, _BODY_LIMIT + 1 - len(body)))
                    if not chunk:
                        break
                    body.extend(chunk)
        except HTTPError as error:
            with error:
                raise TimeTrexError(f"TimeTrex returned HTTP {error.code}.") from None
        except (OSError, HTTPException):
            raise TimeTrexError("Could not reach the TimeTrex API.") from None
        if len(body) > _BODY_LIMIT:
            raise TimeTrexError("TimeTrex returned an oversized collection.")
        document = json.loads(body)
        rows, details = document["api_retval"], document["api_details"]
        if rows is True and details["code"] == "SUCCESS" and details["pager"] is False:
            return []
        if not isinstance(rows, list) or details["code"]:
            raise TimeTrexError("TimeTrex rejected the staffing read.")
        pager = details["pager"]
        if (_number(pager["current_page"]) != 1 or not _flag(pager["is_last_page"])
                or _number(pager["total_rows"]) != len(rows) or len(rows) > _MAX_ROWS):
            raise TimeTrexError("TimeTrex returned an incomplete collection. Narrow the reporting scope.")
        return rows

    def _check_company(self, deadline, session):
        employees = self._rows(_USER, {"id": sorted(self._workers)}, deadline, session)
        ids = [_id(row["id"]) for row in employees if self._company_id(row["company_id"]) == self._company]
        if len(ids) != len(employees) or sorted(ids) != sorted(self._workers):
            raise TimeTrexError("TimeTrex did not return the configured workforce from the expected company.")

    def _assignment(self, employee, site, interval):
        worker = self._workers[employee]
        return StaffingAssignment(worker.staff_id, site, worker.role, worker.qualification, interval)

    def read_scheduled_assignments(self) -> tuple[StaffingAssignment, ...]:
        """Read assigned Working slots, leaving publication and coverage confirmation to the scheduler."""
        def read(deadline, session):
            self._check_company(deadline, session)
            scope = self._window
            rows = self._rows(_SCHEDULE, {
                "include_user_ids": sorted(self._workers),
                "schedule_branch_ids": sorted(key for key, site in self._branches.items() if site == self._site),
                # Include the previous day for ordinary overnight schedules.
                "start_date": int((scope.starts_at - timedelta(days=1)).timestamp()),
                "end_date": int((scope.ends_at + timedelta(days=1)).timestamp()),
            }, deadline, session)
            assignments, seen = [], set()
            for row in rows:
                employee = row["user_id"]
                if employee in (_ZERO, None, False):
                    continue
                ref = _id(row["id"])
                if ref in seen or _id(employee) not in self._workers or self._branches.get(row["branch_id"]) != self._site:
                    raise ValueError("Out-of-scope or duplicate TimeTrex schedule assignment.")
                seen.add(ref)
                if _number(row["status_id"]) != 10:
                    continue
                interval = TimeWindow(
                    datetime.fromtimestamp(_number(row["start_time_stamp"]), timezone.utc),
                    datetime.fromtimestamp(_number(row["end_time_stamp"]), timezone.utc),
                )
                if interval.overlaps(scope):
                    assignments.append((ref, self._assignment(employee, self._site, interval)))
            assignments.sort(key=lambda item: (item[1].staff_id, item[1].window.starts_at, item[0]))
            if overlapping_assignment_references(assignments):
                raise TimeTrexError("TimeTrex returned overlapping assignments for the same worker.")
            return tuple(assignment for _, assignment in assignments)

        return self._run(read)

    def _attendance_evidence(self, deadline, session):
        scope = {"user_id": sorted(self._workers), "pay_period_id": [self._period]}
        sheets = self._rows(_VERIFY, scope, deadline, session)
        approved = {}
        seen = set()
        for sheet in sheets:
            employee = _id(sheet["user_id"])
            if employee in seen or employee not in self._workers or sheet["pay_period_id"] != self._period:
                raise ValueError("Out-of-scope or duplicate TimeTrex timesheet verification.")
            seen.add(employee)
            if _number(sheet["status_id"]) == 50 and _flag(sheet["authorized"]):
                approved[employee] = sheet

        decisions = defaultdict(list)
        sheet_ids = {_id(sheet["id"]): employee for employee, sheet in approved.items()}
        if len(sheet_ids) != len(approved):
            raise ValueError("Duplicate TimeTrex timesheet reference.")
        if sheet_ids:
            for decision in self._rows(_AUTH, {"object_type_id": 90, "object_id": sorted(sheet_ids)}, deadline, session):
                ref = decision["object_id"]
                if ref not in sheet_ids or _number(decision["object_type_id"]) != 90:
                    raise ValueError("Out-of-scope TimeTrex timesheet authorization.")
                decisions[sheet_ids[ref]].append(decision)

        punches = defaultdict(dict)
        punch_ids = set()
        for row in self._rows(_PUNCH, scope, deadline, session):
            ref, employee = _id(row["id"]), _id(row["user_id"])
            if ref in punch_ids or employee not in self._workers or row["pay_period_id"] != self._period:
                raise ValueError("Out-of-scope or duplicate TimeTrex punch.")
            punch_ids.add(ref)
            punches[_id(row["punch_control_id"])][ref] = row

        totals = defaultdict(dict)
        if punches:
            for row in self._rows(_TOTAL, {**scope, "object_type_id": [10]}, deadline, session):
                if (_id(row["user_id"]) not in self._workers or row["pay_period_id"] != self._period
                        or _number(row["object_type_id"]) != 10):
                    raise ValueError("Out-of-scope TimeTrex worked total.")
                control = row["punch_control_id"]
                if control in punches:
                    ref = _id(row["id"])
                    if ref in totals[control]:
                        raise ValueError("Duplicate TimeTrex worked total.")
                    totals[control][ref] = row

        ordered_decisions = {key: sorted(items, key=lambda row: _id(row["id"])) for key, items in decisions.items()}
        return approved, ordered_decisions, dict(punches), dict(totals)

    def _approved_sheets(self, sheets, decisions):
        approved = {}
        for employee, sheet in sheets.items():
            authorizations = decisions.get(employee, ())
            if not authorizations or not all(
                _id(row["created_by_id"]) != employee and _flag(row["authorized"]) for row in authorizations
            ):
                continue
            # Require the exact work to predate a supervisor decision, even if the employee verified later.
            cutoff = min(_changed_at(sheet), max(_changed_at(row) for row in authorizations))
            period = TimeWindow(_instant(sheet["start_date"]), _instant(sheet["end_date"]) + timedelta(seconds=1))
            if period.overlaps(self._window):
                approved[employee] = period, cutoff
        return approved

    def _worked_attendance(self, current, evidence):
        sheets, decisions, punches, totals = evidence
        approved = self._approved_sheets(sheets, decisions)
        if not approved:
            return None

        candidates, unresolved, at_site = [], set(), set()
        for ref, records in punches.items():
            rows = tuple(records.values())
            starts = tuple(_instant(row["time_stamp"]) for row in rows)
            if min(starts) >= self._window.ends_at or (len(starts) > 1 and max(starts) <= self._window.starts_at):
                continue
            reference = f"timetrex/punch-control/{ref}"
            worked_totals = tuple(totals.get(ref, {}).values())
            interval = self._approved_pair(rows, worked_totals, approved)
            if interval is None:
                unresolved.add(reference)
                continue
            employee, branch, window = interval
            if window.overlaps(self._window):
                site = self._branches.get(branch)
                if site == self._site:
                    at_site.add(reference)
                elif site is None:
                    unresolved.add(reference)
                candidates.append((reference, self._assignment(employee, site or branch, TimeWindow(
                    max(window.starts_at, self._window.starts_at), min(window.ends_at, self._window.ends_at),
                ))))
        candidates.sort(key=lambda item: (item[1].staff_id, item[1].window.starts_at, item[0]))
        conflicts = overlapping_assignment_references(candidates)
        local = [(ref, item) for ref, item in candidates if ref in at_site]
        unresolved.update(ref for ref, _ in local if ref in conflicts)
        work = tuple(item for ref, item in local if ref not in conflicts)
        for item in current.assignments:
            if item.window.overlaps(self._window) and not any(
                seen.staff_id == item.staff_id and seen.window.overlaps(item.window) for seen in work
            ):
                unresolved.add(f"scheduled/{item.staff_id}/{item.window.starts_at.isoformat()}")
        return ApprovedAttendance(current.reference, work, tuple(sorted(unresolved)))

    @staticmethod
    def _approved_pair(rows, totals, approved):
        if len(rows) != 2 or len(totals) != 1:
            return None
        total, = totals
        if total["user_id"] not in approved or _flag(total["override"]):
            return None
        clock_in, clock_out = sorted(rows, key=lambda row: _number(row["status_id"]))
        if tuple(_number(row["status_id"]) for row in (clock_in, clock_out)) != (10, 20):
            return None
        employee, branch = total["user_id"], total["branch_id"]
        if any(row["user_id"] != employee or row["branch_id"] != branch
               or _number(row["type_id"]) not in (10, 20, 30) or _flag(row["transfer"]) for row in rows):
            return None
        period, approved_at = approved[employee]
        start, end = (_instant(row["time_stamp"]) for row in (clock_in, clock_out))
        if (not period.starts_at <= start < end <= period.ends_at
                or end >= approved_at or max(_changed_at(row) for row in (*rows, total)) >= approved_at
                or not total["start_time_stamp"] or not total["end_time_stamp"]
                or (start, end) != (_instant(total["start_time_stamp"]), _instant(total["end_time_stamp"]))
                or _number(total["total_time"]) != (end - start).total_seconds()):
            return None
        return employee, branch or _ZERO, TimeWindow(start, end)

    def reconcile(self, roster_series: str, evidence: StaffScheduleEvidence) -> StaffScheduleEvidence:
        """Attach work to a scheduler's existing published roster and confirmed revisions."""
        if roster_series != self._series or any(
            item.location != self._site for snapshot in (evidence.published, *evidence.revisions)
            for item in snapshot.assignments
        ):
            raise ValueError("The scheduler evidence does not match the TimeTrex roster and site.")

        def read(deadline, session):
            self._check_company(deadline, session)
            actual = self._attendance_evidence(deadline, session)
            if actual != self._attendance_evidence(deadline, session):
                raise TimeTrexError("TimeTrex attendance or authorization changed during reconciliation.")
            self._check_company(deadline, session)
            return replace(evidence, attendance=self._worked_attendance(evidence.current, actual))

        return self._run(read)
