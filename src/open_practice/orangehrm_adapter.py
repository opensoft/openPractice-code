"""Read OrangeHRM Starter punches as raw staff-schedule provider evidence."""

import json
import re
from collections.abc import Callable, Iterator, Mapping
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from http.client import HTTPException
from urllib.error import HTTPError
from urllib.parse import urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from open_practice.staff_schedule_provider import provider_message
from open_practice.staffing_variance import TimeWindow


_PAGE_SIZE = 50
_MAX_PAGES = 1000
_MAX_OFFSET = timedelta(hours=14)


class OrangeHRMAttendanceError(RuntimeError):
    """The OrangeHRM clock feed is unavailable or invalid."""


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _punch_time(punch: dict, *, optional: bool = False) -> datetime | None:
    try:
        day, time, offset = punch["userDate"], punch["userTime"], punch["offset"]
        if optional and day is None and time is None and offset is None:
            return None
        if not (
            re.fullmatch(r"\d{4}-\d{2}-\d{2}", day)
            and re.fullmatch(r"\d{2}:\d{2}", time)
            and re.fullmatch(r"[+-]?\d{1,2}(?:\.\d{1,2})?", offset)
        ):
            raise ValueError
        offset_minutes = Decimal(offset) * 60
        if abs(offset_minutes) > _MAX_OFFSET.total_seconds() / 60 or offset_minutes % 1 != 0:
            raise ValueError
        local = datetime.fromisoformat(f"{day}T{time}")
        zone = timezone(timedelta(minutes=int(offset_minutes)))
        return local.replace(tzinfo=zone).astimezone(timezone.utc)
    except (KeyError, TypeError, ValueError, OverflowError):
        raise OrangeHRMAttendanceError("OrangeHRM returned an invalid punch timestamp.") from None


class OrangeHRMAttendanceAdapter:
    """Read mapped employees' clock events from one Starter instance and site."""

    def __init__(
        self, base_url: str, token_provider: Callable[[], str], *, source_id: str,
        location: str, workers: Mapping[int, str], punch_in_history_start: date,
        timeout: float = 10,
    ):
        target = urlsplit(base_url)
        loopback = target.scheme == "http" and target.hostname in ("127.0.0.1", "::1", "localhost")
        if (
            (target.scheme != "https" and not loopback) or not target.hostname
            or target.username is not None or target.password is not None
            or target.query or target.fragment
        ):
            raise ValueError("Use an OrangeHRM HTTPS installation URL or a loopback test URL.")
        if not re.fullmatch(r"[A-Za-z0-9_-]+", source_id) or not location.strip():
            raise ValueError("Configure a stable OrangeHRM instance ID and site.")
        if type(punch_in_history_start) is not date:
            raise ValueError("Configure the earliest OrangeHRM punch-in date to read.")
        self._workers = dict(workers)
        if (
            not self._workers
            or any(type(number) is not int or number < 1 for number in self._workers)
            or any(not isinstance(staff, str) or not staff.strip() for staff in self._workers.values())
            or len(set(self._workers.values())) != len(self._workers)
        ):
            raise ValueError("Map distinct positive OrangeHRM employee numbers to distinct staff IDs.")
        self._attendance_url = f"{base_url.rstrip('/')}/api/v2/attendance/employees"
        self._token_provider = token_provider
        self._source_id = source_id
        self._location = location
        self._history_start = punch_in_history_start
        self._timeout = timeout
        self._opener = build_opener(_NoRedirect)

    def _page(self, employee: int, last_date: date, offset: int) -> tuple[list[dict], int]:
        try:
            token = self._token_provider()
        except Exception:
            raise OrangeHRMAttendanceError("The OrangeHRM access token is unavailable.") from None
        if not isinstance(token, str) or not re.fullmatch(r"[A-Za-z0-9._~+/=-]+", token):
            raise OrangeHRMAttendanceError("The OrangeHRM access token is unavailable.")
        query = urlencode({
            "fromDate": self._history_start.isoformat(), "toDate": last_date.isoformat(),
            "limit": _PAGE_SIZE, "offset": offset,
        })
        request = Request(f"{self._attendance_url}/{employee}/records?{query}", headers={
            "Authorization": f"Bearer {token}", "Accept": "application/json",
        })
        try:
            with self._opener.open(request, timeout=self._timeout) as response:
                payload = json.load(response)
            rows, total = payload["data"], payload["meta"]["total"]
        except HTTPError as error:
            with error:
                raise OrangeHRMAttendanceError(f"OrangeHRM attendance returned HTTP {error.code}.") from None
        except (OSError, HTTPException):
            raise OrangeHRMAttendanceError("Could not reach OrangeHRM attendance.") from None
        except (KeyError, TypeError, ValueError):
            raise OrangeHRMAttendanceError("OrangeHRM returned invalid attendance data.") from None
        if type(total) is not int or total < offset or not isinstance(rows, list):
            raise OrangeHRMAttendanceError("OrangeHRM returned invalid attendance pagination.")
        if len(rows) != min(_PAGE_SIZE, total - offset):
            raise OrangeHRMAttendanceError("OrangeHRM returned an incomplete attendance page.")
        return rows, total

    def _records(self, employee: int, last_date: date) -> Iterator[dict]:
        expected = None
        for offset in range(0, _PAGE_SIZE * _MAX_PAGES, _PAGE_SIZE):
            rows, total = self._page(employee, last_date, offset)
            if expected is None:
                expected = total
            if total != expected:
                raise OrangeHRMAttendanceError("OrangeHRM attendance changed during the read.")
            yield from rows
            if offset + len(rows) == total:
                return
        raise OrangeHRMAttendanceError("OrangeHRM attendance exceeded the read limit.")

    def get_clock_events(self, window: TimeWindow) -> dict:
        """Read minute-precision punches in the requested half-open UTC interval."""
        # Upstream filters on each row's local punch-in date, including when
        # its punch-out falls on a later date or uses a different offset.
        last_date = (window.ends_at + _MAX_OFFSET).date()
        if self._history_start > (window.starts_at - _MAX_OFFSET).date():
            raise ValueError("The clock window starts before the configured OrangeHRM history.")
        records = []
        seen = set()
        for employee, staff_id in self._workers.items():
            for row in self._records(employee, last_date):
                if not isinstance(row, dict) or type(row.get("id")) is not int or row["id"] < 1:
                    raise OrangeHRMAttendanceError("OrangeHRM returned an invalid attendance record ID.")
                record_id = row["id"]
                if record_id in seen:
                    raise OrangeHRMAttendanceError("OrangeHRM returned a duplicate attendance record ID.")
                seen.add(record_id)
                punch_in = _punch_time(row.get("punchIn"))
                punch_out = _punch_time(row.get("punchOut"), optional=True)
                if punch_out is not None and punch_out < punch_in:
                    raise OrangeHRMAttendanceError("OrangeHRM returned a punch-out before punch-in.")
                for direction, at in (("in", punch_in), ("out", punch_out)):
                    if at is not None and window.starts_at <= at < window.ends_at:
                        records.append({
                            "reference": f"orangehrm/{self._source_id}/record/{record_id}/{direction}",
                            "staff_id": staff_id, "at": at.isoformat(), "direction": direction,
                        })
        return provider_message("clock_events", {
            "location": self._location,
            "starts_at": window.starts_at.isoformat(),
            "ends_at": window.ends_at.isoformat(),
            "records": sorted(records, key=lambda event: (event["at"], event["reference"])),
        })
