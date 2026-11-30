"""Read OrangeHRM Starter punches as raw staff-schedule provider evidence."""

import json
import re
from collections.abc import Callable, Mapping
from concurrent.futures import Future
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from http.client import HTTPException
from threading import TIMEOUT_MAX, Lock, Thread
from time import monotonic
from urllib.error import HTTPError
from urllib.parse import urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from open_practice.staff_schedule_provider import provider_message
from open_practice.staffing_variance import TimeWindow


_RECORD_LIMIT = 10_000
_RESPONSE_LIMIT = 8 * 1024 * 1024
_MAX_OFFSET = timedelta(hours=14)


class OrangeHRMAttendanceError(RuntimeError):
    """The OrangeHRM clock feed is unavailable or invalid."""


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _remaining(deadline: float) -> float:
    remaining = deadline - monotonic()
    if remaining <= 0:
        raise OrangeHRMAttendanceError("OrangeHRM attendance read exceeded its deadline.")
    return remaining


def _punch_time(punch: dict, *, optional: bool = False) -> datetime | None:
    try:
        day, time, offset = punch["userDate"], punch["userTime"], punch["offset"]
        if optional and day is None and time is None and offset is None:
            return None
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", day) or not re.fullmatch(r"\d{2}:\d{2}", time):
            raise ValueError
        if type(offset) is str and re.fullmatch(r"[+-]?\d{1,2}(?:\.\d{1,2})?", offset):
            offset = Decimal(offset)
        elif type(offset) is int:
            offset = Decimal(offset)
        if type(offset) is not Decimal or not offset.is_finite() or not -14 <= offset <= 14:
            raise ValueError
        reported_offset = offset.quantize(Decimal("0.01"))
        offset_minutes = reported_offset * 60
        if reported_offset != offset or offset_minutes % 1 != 0:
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
        site_for_punch: Callable[[int, int, str, datetime], str | None],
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
        if not callable(site_for_punch):
            raise ValueError("Provide a trusted source for the site of each OrangeHRM punch.")
        if type(timeout) not in (int, float) or not 0 < timeout <= TIMEOUT_MAX:
            raise ValueError("Use a finite positive OrangeHRM read timeout in seconds.")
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
        self._site_for_punch = site_for_punch
        self._history_start = punch_in_history_start
        self._timeout = timeout
        self._opener = build_opener(_NoRedirect)
        self._read_lock = Lock()

    def _records(self, employee: int, last_date: date, deadline: float) -> list[dict]:
        _remaining(deadline)
        try:
            token = self._token_provider()
        except Exception:
            raise OrangeHRMAttendanceError("The OrangeHRM access token is unavailable.") from None
        if not isinstance(token, str) or not re.fullmatch(r"[A-Za-z0-9._~+/=-]+", token):
            raise OrangeHRMAttendanceError("The OrangeHRM access token is unavailable.")
        query = urlencode({
            "fromDate": self._history_start.isoformat(), "toDate": last_date.isoformat(),
            "limit": _RECORD_LIMIT,
        })
        request = Request(f"{self._attendance_url}/{employee}/records?{query}", headers={
            "Authorization": f"Bearer {token}", "Accept": "application/json",
        })
        try:
            with self._opener.open(request, timeout=_remaining(deadline)) as response:
                body = bytearray()
                while len(body) <= _RESPONSE_LIMIT:
                    _remaining(deadline)
                    chunk = response.read1(min(64 * 1024, _RESPONSE_LIMIT + 1 - len(body)))
                    if not chunk:
                        break
                    body.extend(chunk)
                if len(body) > _RESPONSE_LIMIT:
                    raise OrangeHRMAttendanceError("OrangeHRM attendance response exceeded the size limit.")
                _remaining(deadline)
                payload = json.loads(body, parse_float=Decimal)
            rows, total = payload["data"], payload["meta"]["total"]
        except HTTPError as error:
            with error:
                raise OrangeHRMAttendanceError(f"OrangeHRM attendance returned HTTP {error.code}.") from None
        except (OSError, HTTPException):
            raise OrangeHRMAttendanceError("Could not reach OrangeHRM attendance.") from None
        except (KeyError, TypeError, ValueError):
            raise OrangeHRMAttendanceError("OrangeHRM returned invalid attendance data.") from None
        if type(total) is not int or total < 0 or not isinstance(rows, list):
            raise OrangeHRMAttendanceError("OrangeHRM returned an invalid attendance collection.")
        if total > _RECORD_LIMIT or len(rows) != total:
            # Starter offers offset paging without a snapshot. A second
            # request could silently omit records if the result set shifts.
            raise OrangeHRMAttendanceError("OrangeHRM did not return a complete bounded attendance collection.")
        return rows

    def get_clock_events(self, window: TimeWindow) -> dict:
        """Return site-confirmed punches within one bounded feed read."""
        deadline = monotonic() + self._timeout
        if not self._read_lock.acquire(blocking=False):
            raise OrangeHRMAttendanceError("An OrangeHRM attendance read is already in progress.")
        result: Future[dict] = Future()

        def read():
            try:
                try:
                    message = self._read_clock_events(window, deadline)
                finally:
                    self._read_lock.release()
            except BaseException as error:
                result.set_exception(error)
            else:
                result.set_result(message)

        # The caller's deadline also applies while urllib waits for the
        # connection and headers, whose socket timeout is per operation.
        # Allow only one in-flight read while a timed-out worker unwinds.
        try:
            Thread(target=read, daemon=True).start()
        except BaseException:
            self._read_lock.release()
            raise
        try:
            message = result.result(timeout=_remaining(deadline))
        except TimeoutError:
            raise OrangeHRMAttendanceError("OrangeHRM attendance read exceeded its deadline.") from None
        _remaining(deadline)
        return message

    def _read_clock_events(self, window: TimeWindow, deadline: float) -> dict:
        # Upstream filters on each row's local punch-in date, including when
        # its punch-out falls on a later date or uses a different offset.
        last_date = (window.ends_at + _MAX_OFFSET).date()
        if self._history_start > (window.starts_at - _MAX_OFFSET).date():
            raise ValueError("The clock window starts before the configured OrangeHRM history.")
        records = []
        seen = set()
        for employee, staff_id in self._workers.items():
            for row in self._records(employee, last_date, deadline):
                _remaining(deadline)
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
                    if at is None or not window.starts_at <= at < window.ends_at:
                        continue
                    try:
                        site = self._site_for_punch(employee, record_id, direction, at)
                    except Exception:
                        raise OrangeHRMAttendanceError("The OrangeHRM punch site source is unavailable.") from None
                    if site == self._location:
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
