"""Read Horilla HR attendance against a scheduler's roster evidence."""

import json
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from datetime import date, datetime, time, timedelta, timezone, tzinfo
from http.client import HTTPException
from math import isfinite
from urllib.error import HTTPError
from urllib.parse import urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from open_practice.staff_schedule_provider import StaffScheduleEvidence
from open_practice.staffing_variance import ApprovedAttendance, StaffingAssignment, TimeWindow


_PAGE_SIZE = 100
_BODY_LIMIT = 2 * 1024 * 1024
_ATTENDANCE_PATH = "/api/v1/attendance/attendance/list/validated"


class HorillaAttendanceError(RuntimeError):
    """The Horilla attendance feed is unavailable or inconsistent."""


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


@dataclass(frozen=True)
class HorillaWorker:
    staff_id: str
    role: str
    qualification: str

    def __post_init__(self):
        if any(not isinstance(value, str) or not value.strip()
               for value in (self.staff_id, self.role, self.qualification)):
            raise ValueError("A Horilla worker needs a staff reference, role and qualification.")


def _instant(day: str, clock: str, zone: tzinfo) -> datetime:
    local_time = time.fromisoformat(clock)
    if local_time.tzinfo is not None:
        raise ValueError("Horilla attendance clock fields must contain local wall times.")
    local = datetime.combine(date.fromisoformat(day), local_time)
    instants = set()
    for fold in (0, 1):
        utc = local.replace(tzinfo=zone, fold=fold).astimezone(timezone.utc)
        if utc.astimezone(zone).replace(tzinfo=None) == local:
            instants.add(utc)
    if len(instants) != 1:
        raise ValueError("The Horilla wall time is ambiguous or nonexistent.")
    return instants.pop()


class HorillaAttendanceAdapter:
    """Use verified Horilla approvals as as-built staffing for one site."""

    def __init__(
        self, base_url: str, token_provider: Callable[[], str], *, roster_series: str,
        location: str, window: TimeWindow, clock_zone: tzinfo, attendance_history_start: date,
        workers: Mapping[int, HorillaWorker],
        site_for_approved_interval: Callable[[int, int, TimeWindow], str | None],
        timeout: float = 10,
    ):
        target = urlsplit(base_url)
        loopback = target.scheme == "http" and target.hostname in ("127.0.0.1", "::1", "localhost")
        if (not target.hostname or (target.scheme != "https" and not loopback)
                or target.username is not None or target.password is not None or target.query or target.fragment):
            raise ValueError("Use a Horilla HTTPS installation URL or a loopback test URL.")
        if any(not isinstance(value, str) or not value.strip() for value in (roster_series, location)):
            raise ValueError("Horilla attendance needs a roster series and site.")
        if not isinstance(clock_zone, tzinfo) or type(attendance_history_start) is not date:
            raise ValueError("Configure the Horilla clock zone and earliest relevant attendance date.")
        if attendance_history_start > window.starts_at.astimezone(clock_zone).date():
            raise ValueError("The reporting window starts before the configured Horilla history.")
        if not callable(site_for_approved_interval):
            raise ValueError("Provide trusted approval and site evidence for Horilla attendance.")
        if type(timeout) not in (int, float) or not 0 < timeout <= 86_400 or not isfinite(timeout):
            raise ValueError("Use a finite positive Horilla HTTP timeout of at most one day.")
        self._workers = dict(workers)
        if (not self._workers
                or any(type(employee) is not int or employee < 1 for employee in self._workers)
                or any(not isinstance(worker, HorillaWorker) for worker in self._workers.values())
                or len({worker.staff_id for worker in self._workers.values()}) != len(self._workers)):
            raise ValueError("Map distinct positive Horilla employee IDs to distinct staff references.")
        self._url = base_url.rstrip("/") + _ATTENDANCE_PATH
        self._token_provider = token_provider
        self._opener = build_opener(_NoRedirect)
        self._timeout = timeout
        self._series = roster_series
        self._location = location
        self._window = window
        self._zone = clock_zone
        self._history_start = attendance_history_start
        self._approved_site = site_for_approved_interval

    def _records(self, employee: int, first: date, last: date) -> list[dict]:
        try:
            token = self._token_provider()
        except Exception:
            raise HorillaAttendanceError("The Horilla access token is unavailable.") from None
        if not isinstance(token, str) or not re.fullmatch(r"[A-Za-z0-9._~-]+", token):
            raise HorillaAttendanceError("The Horilla access token is unavailable.")
        query = urlencode({
            "employee": employee, "attendance_date__gte": first.isoformat(),
            "attendance_date__lte": last.isoformat(), "page_size": _PAGE_SIZE,
        })
        request = Request(f"{self._url}?{query}", headers={
            "Authorization": f"Bearer {token}", "Accept": "application/json",
        })
        try:
            with self._opener.open(request, timeout=self._timeout) as response:
                body = response.read(_BODY_LIMIT + 1)
            if len(body) > _BODY_LIMIT:
                raise HorillaAttendanceError("The Horilla attendance response exceeded its size limit.")
            result = json.loads(body)
            rows, count = result["results"], result["count"]
            if (not isinstance(rows, list) or type(count) is not int or len(rows) != count
                    or count > (last - first).days + 1
                    or result["next"] is not None or result["previous"] is not None):
                raise HorillaAttendanceError("Horilla did not return a complete attendance date range.")
        except HTTPError as error:
            with error:
                raise HorillaAttendanceError(f"Horilla attendance returned HTTP {error.code}.") from None
        except (OSError, HTTPException):
            raise HorillaAttendanceError("Could not reach Horilla attendance.") from None
        except (KeyError, TypeError, ValueError, RecursionError):
            raise HorillaAttendanceError("Horilla returned malformed attendance data.") from None
        return rows

    def reconcile(self, roster_series: str, evidence: StaffScheduleEvidence) -> StaffScheduleEvidence:
        """Reconcile attendance while preserving roster snapshots and coverage links."""
        if roster_series != self._series or any(
            assignment.location != self._location
            for snapshot in (evidence.published, *evidence.revisions)
            for assignment in snapshot.assignments
        ):
            raise ValueError("The scheduler evidence does not match the Horilla roster and site.")
        return replace(evidence, attendance=self._attendance(evidence.current))

    def _attendance(self, current):
        scope = self._window
        last_day = scope.ends_at.astimezone(self._zone).date()
        worked = []
        unresolved = set()
        seen_ids = set()
        for employee, worker in self._workers.items():
            first = self._history_start
            while first <= last_day:
                last = first + timedelta(days=min(_PAGE_SIZE - 1, (last_day - first).days))
                seen_days = set()
                for row in self._records(employee, first, last):
                    try:
                        ref = row["id"]
                        day = date.fromisoformat(row["attendance_date"])
                        if (type(ref) is not int or ref < 1 or ref in seen_ids or day in seen_days
                                or not first <= day <= last or type(row["employee_id"]) is not int
                                or row["employee_id"] != employee or row["attendance_validated"] is not True):
                            raise ValueError
                    except (KeyError, TypeError, ValueError):
                        raise HorillaAttendanceError("Unexpected identity, date or state in validated Horilla attendance.") from None
                    seen_ids.add(ref)
                    seen_days.add(day)
                    interval = self._worked_interval(row, employee, ref, unresolved)
                    if interval is not None:
                        worked.append(StaffingAssignment(
                            worker.staff_id, self._location, worker.role, worker.qualification, interval,
                        ))
                if last == last_day:
                    break
                first = last + timedelta(days=1)

        if not worked:
            return None
        for assignment in current.assignments:
            if assignment.window.overlaps(scope) and not any(
                interval.staff_id == assignment.staff_id and interval.window.overlaps(assignment.window)
                for interval in worked
            ):
                unresolved.add(f"scheduled/{assignment.staff_id}/{assignment.window.starts_at.isoformat()}")
        worked.sort(key=lambda assignment: (assignment.staff_id, assignment.window.starts_at))
        try:
            return ApprovedAttendance(current.reference, tuple(worked), tuple(sorted(unresolved)))
        except ValueError:
            raise HorillaAttendanceError("Horilla returned overlapping approved worked intervals.") from None

    def _worked_interval(self, row, employee, ref, unresolved):
        scope = self._window
        reference = f"horilla/attendance/{ref}"
        try:
            starts = _instant(row["attendance_clock_in_date"], row["attendance_clock_in"], self._zone)
            if starts >= scope.ends_at:
                return None
            ends = _instant(row["attendance_clock_out_date"], row["attendance_clock_out"], self._zone)
            window = TimeWindow(starts, ends)
            if not window.overlaps(scope):
                return None
            total = row["attendance_worked_hour"]
            if not re.fullmatch(r"[0-9]{1,7}:[0-5][0-9]", total):
                raise ValueError
            hours, minutes = map(int, total.split(":"))
            if ends - starts != timedelta(hours=hours, minutes=minutes):
                raise ValueError
        except (KeyError, TypeError, ValueError, OverflowError):
            unresolved.add(reference)
            return None
        try:
            site = self._approved_site(employee, ref, window)
        except Exception:
            raise HorillaAttendanceError("The Horilla approval and site evidence source is unavailable.") from None
        if site is None:
            unresolved.add(reference)
        if site != self._location:
            return None
        return TimeWindow(max(starts, scope.starts_at), min(ends, scope.ends_at))
