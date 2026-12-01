"""Reconcile Odoo Community attendance with current HR approval evidence."""

import json
import math
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from http.client import HTTPException
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from open_practice.attendance_approvals import read_approval_rows
from open_practice.feed_deadline import FeedDeadline
from open_practice.staff_schedule_provider import StaffScheduleEvidence
from open_practice.staffing_variance import (
    ApprovedAttendance, StaffingAssignment, TimeWindow, overlapping_assignment_references,
)


APPROVAL_CONTRACT = "openpractice-odoo-approvals/1.0"
_BODY_LIMIT = 4 * 1024 * 1024
_ATTENDANCE_LIMIT = 2000
_ODOO_TIME = "%Y-%m-%d %H:%M:%S"
_ODOO_TIME_PATTERN = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2} [0-9]{2}:[0-9]{2}:[0-9]{2}")
_ATTENDANCE_FIELDS = (
    "id", "employee_id", "check_in", "check_out", "worked_hours", "write_date", "in_mode", "out_mode",
)


class OdooAttendanceError(RuntimeError):
    """The Odoo attendance or approval feed is unavailable or inconsistent."""


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _positive_id(value):
    if type(value) is not int or value < 1:
        raise ValueError("Expected a positive Odoo record ID.")
    return value


def _odoo_instant(value):
    # Odoo serializes ORM datetimes as whole-second UTC strings without an offset.
    if not isinstance(value, str) or _ODOO_TIME_PATTERN.fullmatch(value) is None:
        raise ValueError("Expected an Odoo ORM datetime.")
    return datetime.strptime(value, _ODOO_TIME).replace(tzinfo=timezone.utc)


@dataclass(frozen=True)
class OdooWorker:
    staff_id: str
    role: str
    qualification: str

    def __post_init__(self):
        if any(not isinstance(value, str) or not value.strip()
               for value in (self.staff_id, self.role, self.qualification)):
            raise ValueError("Map Odoo employees to staff IDs, roles and qualifications.")


@dataclass(frozen=True)
class _ClockRecord:
    employee: int
    starts_at: datetime
    ends_at: datetime | None
    worked_hours: float
    write_date: datetime
    in_mode: str
    out_mode: str | bool


class OdooAttendanceAdapter:
    """Attach approved actuals to a separately supplied published and revised roster."""

    def __init__(
        self, origin: str, *, database: str, company_id: int, token_provider: Callable[[], str],
        roster_series: str, location: str, window: TimeWindow, workers: Mapping[int, OdooWorker],
        approval_export_provider: Callable[[], dict], timeout: float = 20,
    ):
        target = urlsplit(origin)
        loopback = target.scheme == "http" and target.hostname in {"127.0.0.1", "localhost", "::1"}
        if (not (target.scheme == "https" or loopback) or not target.hostname
                or target.username or target.password or target.path or target.query or target.fragment
                or origin != f"{target.scheme}://{target.netloc}"):
            raise ValueError("Use an Odoo HTTPS origin or an HTTP loopback test origin.")
        if not isinstance(database, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", database):
            raise ValueError("Configure an Odoo database name.")
        if not callable(token_provider) or not callable(approval_export_provider):
            raise ValueError("Configure Odoo API credentials and an HR-controlled approval source.")
        if type(timeout) not in (int, float) or not 0 < timeout <= 86_400:
            raise ValueError("Configure a finite positive Odoo read timeout.")
        if (any(not isinstance(value, str) or not value.strip() for value in (roster_series, location))
                or not isinstance(window, TimeWindow)):
            raise ValueError("Configure an Odoo roster series, reporting site and window.")
        self._workers = {_positive_id(employee): worker for employee, worker in workers.items()}
        if (not self._workers or any(not isinstance(row, OdooWorker) for row in self._workers.values())
                or len({row.staff_id for row in self._workers.values()}) != len(self._workers)):
            raise ValueError("Map distinct Odoo employee IDs to distinct workforce references.")
        self._origin, self._database, self._company_id = origin, database, _positive_id(company_id)
        self._token_provider, self._approval_export_provider = token_provider, approval_export_provider
        self._series, self._location, self._window = roster_series, location, window
        self._opener = build_opener(_NoRedirect)
        self._deadline = FeedDeadline(timeout, OdooAttendanceError, "Odoo attendance")

    def _search_read(self, model, domain, fields, limit, deadline, token):
        payload = {
            "domain": domain, "fields": fields, "load": None, "limit": limit, "order": "id ASC",
            "context": {"allowed_company_ids": [self._company_id], "active_test": False},
        }
        request = Request(
            f"{self._origin}/json/2/{model}/search_read", data=json.dumps(payload).encode(),
            headers={"Authorization": f"Bearer {token}", "X-Odoo-Database": self._database,
                     "Accept": "application/json", "Content-Type": "application/json"},
        )
        try:
            with self._opener.open(request, timeout=self._deadline.remaining(deadline)) as response:
                if response.status != 200:
                    raise OdooAttendanceError("Odoo returned an unexpected attendance response.")
                body = bytearray()
                while len(body) <= _BODY_LIMIT:
                    self._deadline.remaining(deadline)
                    chunk = response.read1(min(64 * 1024, _BODY_LIMIT + 1 - len(body)))
                    if not chunk:
                        break
                    body.extend(chunk)
            if len(body) > _BODY_LIMIT:
                raise OdooAttendanceError("The Odoo response exceeded its size limit.")
            rows = json.loads(body)
            if not isinstance(rows, list) or len(rows) >= limit:
                raise OdooAttendanceError("Odoo returned an invalid collection or exceeded the read limit.")
            return rows
        except HTTPError as error:
            with error:
                raise OdooAttendanceError(f"Odoo JSON-2 returned HTTP {error.code}.") from None
        except (OSError, HTTPException):
            raise OdooAttendanceError("Could not reach the Odoo JSON-2 API.") from None

    def _employees(self, deadline, token):
        ids = sorted(self._workers)
        rows = self._search_read(
            "hr.employee", [["id", "in", ids], ["company_id", "=", self._company_id]],
            ("id", "company_id"), len(ids) + 1, deadline, token,
        )
        returned = [_positive_id(row["id"]) for row in rows if _positive_id(row["company_id"]) == self._company_id]
        if len(returned) != len(rows) or returned != ids:
            raise OdooAttendanceError("Odoo did not return the configured workforce for this company.")

    def _records(self, deadline, token):
        scope = self._window
        domain = [
            ["employee_id", "in", sorted(self._workers)], ["employee_id.company_id", "=", self._company_id],
            ["check_in", "<=", scope.ends_at.strftime(_ODOO_TIME)], "|",
            ["check_out", ">", scope.starts_at.strftime(_ODOO_TIME)], ["check_out", "=", False],
        ]
        rows = self._search_read("hr.attendance", domain, _ATTENDANCE_FIELDS, _ATTENDANCE_LIMIT + 1, deadline, token)
        records = {}
        previous = 0
        for row in rows:
            ref, employee = _positive_id(row["id"]), _positive_id(row["employee_id"])
            start = _odoo_instant(row["check_in"])
            end = None if row["check_out"] is False else _odoo_instant(row["check_out"])
            hours = row["worked_hours"]
            if (ref <= previous or employee not in self._workers or start > scope.ends_at
                    or (end is not None and (end < start or end <= scope.starts_at))
                    or type(hours) not in (int, float) or not math.isfinite(hours) or hours < 0):
                raise ValueError("Unexpected Odoo attendance record.")
            in_mode, out_mode = row["in_mode"], row["out_mode"]
            if (in_mode not in {"manual", "kiosk", "systray", "technical"}
                    or out_mode not in {"manual", "kiosk", "systray", "technical", "auto_check_out", False}):
                raise ValueError("Unknown Odoo attendance mode.")
            previous = ref
            if start < scope.ends_at:
                records[ref] = _ClockRecord(employee, start, end, hours, _odoo_instant(row["write_date"]), in_mode, out_mode)
        return records

    def _approvals(self):
        try:
            document = self._approval_export_provider()
            if (document["contract"] != APPROVAL_CONTRACT
                    or document["origin"] != self._origin or document["database"] != self._database
                    or _positive_id(document["company_id"]) != self._company_id):
                raise ValueError("The approval export does not match the Odoo company.")
            rows = document["approvals"]
            approvals = read_approval_rows(rows)
            return {row["attendance_id"]: (approvals[row["attendance_id"]], _odoo_instant(row["write_date"]))
                    for row in rows}
        except Exception:
            raise OdooAttendanceError("The Odoo approval export is unavailable, invalid, or out of scope.") from None

    def _reconcile(self, current, deadline):
        try:
            token = self._token_provider()
        except Exception:
            raise OdooAttendanceError("The Odoo API key is unavailable.") from None
        if not isinstance(token, str) or not re.fullmatch(r"[A-Za-z0-9._~+/-]+=*", token):
            raise OdooAttendanceError("The Odoo API key is unavailable.")
        try:
            approvals = self._approvals()
            self._employees(deadline, token)
            records = self._records(deadline, token)
            if records != self._records(deadline, token):
                raise OdooAttendanceError("Odoo attendance changed during reconciliation.")
            self._employees(deadline, token)
            if approvals != self._approvals():
                raise OdooAttendanceError("Odoo attendance approvals changed during reconciliation.")
        except (KeyError, TypeError, ValueError, AttributeError, OverflowError, RecursionError):
            raise OdooAttendanceError("Odoo returned invalid or inconsistent attendance data.") from None
        return self._worked_intervals(current, records, approvals)

    @staticmethod
    def _verified_segments(record, approval):
        if (approval is None or record.ends_at is None or record.ends_at <= record.starts_at
                or record.in_mode == "technical" or record.out_mode in {False, "technical", "auto_check_out"}):
            return None
        signoff, write_date = approval
        if (record.employee != signoff.employee_id or record.write_date != write_date
                or signoff.clock_span != TimeWindow(record.starts_at, record.ends_at)):
            return None
        seconds = sum((segment.window.ends_at - segment.window.starts_at).total_seconds()
                      for segment in signoff.worked_segments)
        if not math.isclose(seconds / 3600, record.worked_hours, rel_tol=0, abs_tol=1e-8):
            return None
        return signoff.worked_segments

    def _worked_intervals(self, current, records, approvals):
        candidates, unresolved = [], set()
        has_approval = False
        for ref, record in records.items():
            reference = f"odoo/attendance/{ref}"
            segments = self._verified_segments(record, approvals.get(ref))
            if segments is None:
                unresolved.add(reference)
                continue
            has_approval = True
            worker = self._workers[record.employee]
            for index, segment in enumerate(segments):
                if not segment.window.overlaps(self._window):
                    continue
                clipped = TimeWindow(max(segment.window.starts_at, self._window.starts_at),
                                     min(segment.window.ends_at, self._window.ends_at))
                candidates.append(((reference, index), StaffingAssignment(
                    worker.staff_id, segment.location, worker.role, worker.qualification, clipped,
                )))

        if not has_approval:
            return None
        candidates.sort(key=lambda item: (item[1].staff_id, item[1].window.starts_at, item[0]))
        conflicts = overlapping_assignment_references(candidates)
        on_site = [(key, item) for key, item in candidates if item.location == self._location]
        unresolved.update(key[0] for key, _ in on_site if key in conflicts)
        worked = tuple(item for key, item in on_site if key not in conflicts)
        for assignment in current.assignments:
            if assignment.window.overlaps(self._window) and not any(
                item.staff_id == assignment.staff_id and item.window.overlaps(assignment.window) for item in worked
            ):
                unresolved.add(f"scheduled/{assignment.staff_id}/{assignment.window.starts_at.isoformat()}")
        return ApprovedAttendance(current.reference, worked, tuple(sorted(unresolved)))

    def reconcile(self, roster_series: str, evidence: StaffScheduleEvidence) -> StaffScheduleEvidence:
        """Reconcile approved work without changing scheduler-owned evidence."""
        if roster_series != self._series or any(
            assignment.location != self._location
            for snapshot in (evidence.published, *evidence.revisions) for assignment in snapshot.assignments
        ):
            raise ValueError("The scheduler evidence does not match the Odoo roster and site.")
        return self._deadline.run(lambda deadline: replace(
            evidence, attendance=self._reconcile(evidence.current, deadline),
        ))
