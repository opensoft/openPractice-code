"""Map a BambooHR schedule and approved clock entries to AP-11 evidence."""

import json
import re
import sqlite3
from collections import defaultdict
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from http.client import HTTPException
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener
from uuid import UUID
from zoneinfo import ZoneInfo

from open_practice.feed_deadline import FeedDeadline
from open_practice.staff_schedule_provider import OpenShiftRequest, StaffScheduleEvidence
from open_practice.staffing_variance import (
    ApprovedAttendance, RosterSnapshot, StaffingAssignment, TimeWindow,
    overlapping_assignment_references,
)


_SHIFTS = "/scheduling/shifts"
_CLAIMS = "/scheduling/shift-claims"
_TIMESHEETS = "/time-tracking/timesheets"
_CLOCK_ENTRIES = "/time-tracking/clock-entries"
_PAGE_SIZE = 100
_BODY_LIMIT = 4 * 1024 * 1024


class BambooHRError(RuntimeError):
    """BambooHR evidence is unavailable or a coverage post cannot be verified."""


class _BambooHRHTTPError(BambooHRError):
    def __init__(self, status):
        self.status = status
        super().__init__(f"BambooHR returned HTTP {status}.")


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _positive_id(value):
    if type(value) is not int or value < 1:
        raise ValueError("Expected a positive BambooHR identifier.")
    return value


def _uuid(value):
    if not isinstance(value, str) or str(UUID(value)) != value:
        raise ValueError("Expected a canonical BambooHR UUID.")
    return value


def _shift_id(value):
    # The schedule also includes virtual instances of recurring shifts.
    if not isinstance(value, str) or not re.fullmatch(r"[a-f0-9-]{36}(?:_[0-9]{8}T[0-9]{6})?", value):
        raise ValueError("Invalid BambooHR shift reference.")
    _uuid(value[:36])
    return value


def _timestamp(value):
    if not isinstance(value, str):
        raise ValueError("BambooHR must supply a timestamp.")
    instant = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if instant.utcoffset() is None:
        raise ValueError("BambooHR timestamps require an offset.")
    return instant.astimezone(timezone.utc)


def _wire_time(instant):
    return instant.isoformat().replace("+00:00", "Z")


@dataclass(frozen=True)
class BambooHRWorker:
    staff_id: str
    role: str
    qualification: str

    def __post_init__(self):
        if any(not isinstance(value, str) or not value.strip()
               for value in (self.staff_id, self.role, self.qualification)):
            raise ValueError("Map BambooHR employees to staff IDs, roles and qualifications.")


@dataclass(frozen=True)
class BambooHRRoster:
    series: str
    schedule_id: str
    location: str
    window: TimeWindow
    zone: ZoneInfo

    def __post_init__(self):
        _uuid(self.schedule_id)
        if (any(not isinstance(value, str) or not value.strip() for value in (self.series, self.location))
                or not isinstance(self.zone, ZoneInfo) or not isinstance(self.window, TimeWindow)
                or self.window.ends_at - self.window.starts_at > timedelta(days=28)):
            raise ValueError("Configure a BambooHR roster, site, IANA zone and window of at most 28 days.")


class BambooHRAdapter:
    """Track one native schedule and its mapped employees within a fixed window."""

    def __init__(self, token_provider, roster, *, origin, workers, history_path: str | Path, timeout=20):
        target = urlsplit(origin)
        tenant = target.scheme == "https" and re.fullmatch(
            r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.bamboohr\.com", target.netloc,
        )
        loopback = target.scheme == "http" and target.hostname in {"127.0.0.1", "localhost", "::1"}
        if (not (tenant or loopback) or target.username or target.password
                or target.path or target.query or target.fragment or origin != f"{target.scheme}://{target.netloc}"):
            raise ValueError("Use a BambooHR company HTTPS origin or an HTTP loopback test origin.")
        if not callable(token_provider) or type(timeout) not in (int, float) or not 0 < timeout <= 86_400:
            raise ValueError("Configure a BambooHR OAuth token supplier and a finite positive timeout.")
        self._workers = {_positive_id(key): value for key, value in workers.items()}
        if (not self._workers or any(not isinstance(worker, BambooHRWorker) for worker in self._workers.values())
                or len({worker.staff_id for worker in self._workers.values()}) != len(self._workers)):
            raise ValueError("Map distinct BambooHR employee IDs to distinct workforce references.")
        self._history_path = str(history_path)
        if self._history_path in {"", ":memory:"}:
            raise ValueError("A BambooHR roster requires a durable history file.")
        self._roster = roster
        self._origin = origin
        self._token_provider = token_provider
        self._opener = build_opener(_NoRedirect)
        self._deadline = FeedDeadline(timeout, BambooHRError, "BambooHR staffing")
        identity = json.dumps((
            origin, roster.series, roster.schedule_id, roster.location, roster.zone.key,
            roster.window.starts_at.isoformat(), roster.window.ends_at.isoformat(),
            sorted((key, worker.staff_id, worker.role, worker.qualification) for key, worker in self._workers.items()),
        ))
        with self._transaction() as db:
            db.execute("CREATE TABLE IF NOT EXISTS scope (slot INTEGER PRIMARY KEY CHECK (slot = 1), identity TEXT NOT NULL)")
            db.execute("INSERT OR IGNORE INTO scope VALUES (1, ?)", (identity,))
            if db.execute("SELECT identity FROM scope WHERE slot = 1").fetchone()[0] != identity:
                raise ValueError("Use a separate history file for each BambooHR roster scope.")
            db.execute(
                "CREATE TABLE IF NOT EXISTS observations (sequence INTEGER PRIMARY KEY, "
                "observed_at TEXT NOT NULL, shifts TEXT NOT NULL)"
            )
            db.execute(
                "CREATE TABLE IF NOT EXISTS coverage_requests (correlation TEXT PRIMARY KEY, "
                "requirements TEXT NOT NULL, shift_id TEXT UNIQUE)"
            )
            # Published assignments can prove the site of approved work before a claim is confirmed.
            db.execute(
                "CREATE TABLE IF NOT EXISTS attendance_only_windows (shift_id TEXT, employee INTEGER, "
                "starts_at TEXT, ends_at TEXT, PRIMARY KEY (shift_id, employee, starts_at, ends_at))"
            )
            db.execute(
                "CREATE TABLE IF NOT EXISTS staffing_poll (slot INTEGER PRIMARY KEY CHECK (slot = 1), "
                "issued INTEGER NOT NULL, accepted INTEGER NOT NULL)"
            )
            db.execute("INSERT OR IGNORE INTO staffing_poll VALUES (1, 0, 0)")

    @contextmanager
    def _transaction(self):
        try:
            with closing(sqlite3.connect(self._history_path, timeout=5)) as db, db:
                db.execute("BEGIN IMMEDIATE")
                yield db
        except sqlite3.Error:
            raise BambooHRError("The BambooHR roster history is unavailable.") from None

    def _run(self, action):
        def operation(deadline):
            try:
                token = self._token_provider()
            except Exception:
                raise BambooHRError("The BambooHR OAuth token is unavailable.") from None
            if not isinstance(token, str) or not re.fullmatch(r"[A-Za-z0-9._~+/-]+=*", token):
                raise BambooHRError("The BambooHR OAuth token is unavailable.")
            try:
                return action(deadline, token)
            except (KeyError, TypeError, ValueError, AttributeError, OverflowError, RecursionError):
                raise BambooHRError("BambooHR returned invalid or inconsistent staffing data.") from None

        return self._deadline.run(operation)

    def _request(self, deadline, token, path, *, query=None, payload=None):
        url = self._origin + "/api/v1" + path + ("?" + urlencode(query) if query else "")
        headers = {"Accept": "application/json", "Authorization": f"Bearer {token}"}
        if payload is not None:
            headers["Content-Type"] = "application/json"
        request = Request(url, headers=headers, data=json.dumps(payload).encode() if payload is not None else None)
        try:
            with self._opener.open(request, timeout=self._deadline.remaining(deadline)) as response:
                if response.status != (201 if payload is not None else 200):
                    raise BambooHRError("BambooHR returned an unexpected HTTP response.")
                body = bytearray()
                while len(body) <= _BODY_LIMIT:
                    self._deadline.remaining(deadline)
                    chunk = response.read1(min(64 * 1024, _BODY_LIMIT + 1 - len(body)))
                    if not chunk:
                        break
                    body.extend(chunk)
            if len(body) > _BODY_LIMIT:
                raise BambooHRError("The BambooHR response exceeded its size limit.")
            return json.loads(body)
        except HTTPError as error:
            with error:
                raise _BambooHRHTTPError(error.code) from None
        except (OSError, HTTPException):
            raise BambooHRError("Could not reach the BambooHR API.") from None

    def _rows(self, deadline, token, path, **query):
        rows, total = {}, None
        for page in range(1, 51):
            document = self._request(deadline, token, path, query={**query, "page": page, "pageSize": _PAGE_SIZE})
            data, meta = document["data"], document["meta"]
            found = meta["totalItems"]
            if (type(found) is not int or found < 0 or meta["page"] != page or meta["pageSize"] != _PAGE_SIZE
                    or (total is not None and found != total) or not isinstance(data, list)
                    or len(data) != min(_PAGE_SIZE, max(0, found - len(rows)))):
                raise BambooHRError("BambooHR returned an incomplete or changing collection.")
            total = found
            for row in data:
                ref = row["id"]
                if ref in rows:
                    raise BambooHRError("BambooHR returned duplicate IDs in a collection.")
                rows[ref] = row
            if len(rows) == total:
                return rows
        raise BambooHRError("The BambooHR collection exceeded its page limit.")

    def _shifts(self, deadline, token, window):
        rows = self._rows(
            deadline, token, _SHIFTS, scheduleIds=self._roster.schedule_id,
            start=_wire_time(window.starts_at), end=_wire_time(window.ends_at), statuses="published",
        )
        for ref, row in rows.items():
            _shift_id(ref)
            if row["scheduleId"] != self._roster.schedule_id or row["status"] != "published":
                raise ValueError("BambooHR returned a shift outside the published schedule.")
        return rows

    def _assignment(self, employee, window):
        worker = self._workers[employee]
        return StaffingAssignment(worker.staff_id, self._roster.location, worker.role, worker.qualification, window)

    @staticmethod
    def _window(row):
        return TimeWindow(_timestamp(row["start"]), _timestamp(row["end"]))

    def _published_assignments(self, shifts):
        current = {}
        for ref, row in shifts.items():
            window = self._window(row)
            if not window.overlaps(self._roster.window):
                continue
            # Unpublished changes are nested separately from the current employeeIds.
            employees = row.get("employeeIds", [])
            if not isinstance(employees, list) or len({_positive_id(key) for key in employees}) != len(employees):
                raise ValueError("BambooHR returned invalid assignees.")
            for employee in employees:
                if employee in self._workers:
                    current[ref, employee] = self._assignment(employee, window)
        return current

    def _observations(self, db, shifts, claims):
        # A post can complete during the provider reads. Include its reservation here,
        # even if this poll did not yet have a shift ID to use for the claims feed.
        requests = db.execute("SELECT correlation, shift_id, requirements FROM coverage_requests").fetchall()
        tracked = {ref: correlation for correlation, ref, _ in requests if ref is not None}
        reserved = {f"openPractice {correlation}" for correlation, ref, _ in requests if ref is None}
        current = self._published_assignments(shifts)
        links = self._coverage_links(requests, claims, current)
        confirmed = set(links)
        records, attendance_only = [], []
        for (ref, employee), assignment in current.items():
            window = assignment.window
            row = (ref, employee, window.starts_at.isoformat(), window.ends_at.isoformat())
            if ref in tracked:
                pending = (tracked[ref], assignment) not in confirmed
            else:
                pending = shifts[ref].get("name") in reserved
            if pending:
                attendance_only.append(row)
            else:
                records.append(row)
        db.executemany("INSERT OR IGNORE INTO attendance_only_windows VALUES (?, ?, ?, ?)", attendance_only)

        serialized = json.dumps(sorted(records))
        history = db.execute("SELECT sequence, observed_at, shifts FROM observations ORDER BY sequence").fetchall()
        if not history or history[-1][2] != serialized:
            now = datetime.now(timezone.utc)
            if history:
                now = max(now, _timestamp(history[-1][1]))
            observation = (len(history) + 1, now.isoformat(), serialized)
            db.execute("INSERT INTO observations VALUES (?, ?, ?)", observation)
            history.append(observation)

        snapshots, assigned = [], defaultdict(set)
        for sequence, observed_at, evidence in history:
            assignments = []
            for shift_id, employee, start, end in json.loads(evidence):
                window = TimeWindow(_timestamp(start), _timestamp(end))
                assigned[shift_id, employee].add(window)
                assignments.append(self._assignment(employee, window))
            snapshots.append(RosterSnapshot(
                f"bamboohr/{self._roster.series}/{sequence}", _timestamp(observed_at), "bamboohr",
                "Published schedule captured" if sequence == 1 else "Published schedule changed",
                tuple(assignments),
            ))
        for shift_id, employee, start, end in db.execute(
            "SELECT shift_id, employee, starts_at, ends_at FROM attendance_only_windows"
        ):
            assigned[shift_id, employee].add(TimeWindow(_timestamp(start), _timestamp(end)))
        return tuple(snapshots), assigned, links

    @staticmethod
    def _coverage_links(requests, claims, assignments):
        links = set()
        for correlation, shift_id, requirements in requests:
            wanted = json.loads(requirements)
            window = TimeWindow(_timestamp(wanted["starts_at"]), _timestamp(wanted["ends_at"]))
            for claim_id, claim in claims.get(shift_id, {}).items():
                _uuid(claim_id)
                employee = _positive_id(claim["employeeId"])
                if claim["shiftId"] != shift_id:
                    raise ValueError("BambooHR returned a claim for a different shift.")
                assignment = assignments.get((shift_id, employee))
                if (claim["status"] == "approved" and assignment is not None
                        and (assignment.role, assignment.qualification) == (wanted["role"], wanted["qualification"])
                        and assignment.window.starts_at <= window.starts_at
                        and assignment.window.ends_at >= window.ends_at):
                    links.add((correlation, assignment))
        return tuple(sorted(links, key=lambda link: (link[0], link[1].staff_id)))

    def _period_days(self):
        window = self._roster.window
        # Include a prior local day to catch overnight entries attributed to their start date.
        first = window.starts_at.astimezone(self._roster.zone).date()
        last = (window.ends_at - timedelta(microseconds=1)).astimezone(self._roster.zone).date()
        return first, last

    @staticmethod
    def _approved(sheet):
        if sheet["status"] != "APPROVED" or sheet["type"] not in {"CLOCK", "SINGLE", "MULTIPLE"}:
            return None
        _positive_id(sheet["approvedBy"])
        approved_at = _timestamp(sheet["approvedAt"])
        if _timestamp(sheet["hoursLastChangedAt"]) <= approved_at:
            return approved_at
        return None

    def _clock_intervals(self, deadline, token):
        first, last = self._period_days()
        earliest = first - timedelta(days=1)
        unresolved, candidates, seen_entries = set(), [], set()
        approved = False
        sheet_fields = ("id", "employeeId", "startDate", "endDate", "type", "status",
                        "approvedBy", "approvedAt", "hoursLastChangedAt")
        for employee in sorted(self._workers):
            sheets = self._rows(
                deadline, token, _TIMESHEETS,
                filter=f"employeeId eq {employee} and startDate le {last} and endDate ge {earliest}",
            )
            for sheet_id, sheet in sheets.items():
                _positive_id(sheet_id)
                start = date.fromisoformat(sheet["startDate"])
                end = date.fromisoformat(sheet["endDate"])
                if _positive_id(sheet["employeeId"]) != employee or start > end or start > last or end < earliest:
                    raise ValueError("BambooHR returned an out-of-scope timesheet.")
                approved_at = self._approved(sheet)
                if approved_at is None:
                    continue
                entries = self._rows(deadline, token, _CLOCK_ENTRIES,
                                     filter=f"timesheetId eq {sheet_id} and employeeId eq {employee}")
                later = self._request(deadline, token, f"{_TIMESHEETS}/{sheet_id}")
                if any(later[field] != sheet[field] for field in sheet_fields):
                    raise BambooHRError("BambooHR timesheet approval changed during readback.")
                approved |= end >= first
                for ref, row in entries.items():
                    if (_positive_id(ref) in seen_entries or _positive_id(row["timesheetId"]) != sheet_id
                            or _positive_id(row["employeeId"]) != employee):
                        raise ValueError("BambooHR returned duplicate or mismatched clock entries.")
                    seen_entries.add(ref)
                    day = date.fromisoformat(row["date"])
                    if not start <= day <= end:
                        raise ValueError("BambooHR returned a clock entry outside its timesheet.")
                    starts_at = _timestamp(row["start"])
                    reference = f"bamboohr/clock/{ref}"
                    if row["end"] is None:
                        if starts_at < self._roster.window.ends_at:
                            unresolved.add(reference)
                        continue
                    interval = TimeWindow(starts_at, _timestamp(row["end"]))
                    if not interval.overlaps(self._roster.window):
                        continue
                    # Use all overlapping approved-sheet entries to detect conflicts before site attribution.
                    candidates.append((reference, self._assignment(employee, interval), row, employee, approved_at))

        if not approved and not candidates:
            return None
        return candidates, unresolved

    def _attendance(self, current, assigned, feed):
        if feed is None:
            return None
        candidates, unresolved = feed
        candidates.sort(key=lambda item: (item[1].staff_id, item[1].window.starts_at, item[0]))
        conflicts = overlapping_assignment_references((ref, item) for ref, item, *_ in candidates)
        work = []
        for ref, item, row, employee, approved_at in candidates:
            shift_id = row.get("schedulingShiftId")
            # A clock entry can reference only a persisted shift, even if the roster lists virtual occurrences.
            if shift_id is not None:
                try:
                    _uuid(shift_id)
                except ValueError:
                    unresolved.add(ref)
                    continue
            windows = assigned.get((shift_id, employee), ())
            if (ref in conflicts or _timestamp(row["updatedAt"]) > approved_at
                    or item.window.ends_at > approved_at or not windows):
                unresolved.add(ref)
                continue
            # Retain work attributed to a formerly published assignment after a roster edit.
            window = self._roster.window
            start, end = max(window.starts_at, item.window.starts_at), min(window.ends_at, item.window.ends_at)
            covered = []
            for shift in sorted(windows, key=lambda item: (item.starts_at, item.ends_at)):
                left, right = max(start, shift.starts_at), min(end, shift.ends_at)
                if left >= right:
                    continue
                if covered and left <= covered[-1].ends_at:
                    previous = covered.pop()
                    left, right = previous.starts_at, max(previous.ends_at, right)
                covered.append(TimeWindow(left, right))
            if covered != [TimeWindow(start, end)]:
                unresolved.add(ref)
            work.extend(self._assignment(employee, segment) for segment in covered)
        for assignment in current.assignments:
            if assignment.window.overlaps(self._roster.window) and not any(
                item.staff_id == assignment.staff_id and item.window.overlaps(assignment.window) for item in work
            ):
                unresolved.add(f"scheduled/{assignment.staff_id}/{assignment.window.starts_at.isoformat()}")
        return ApprovedAttendance(current.reference, tuple(work), tuple(sorted(unresolved)))

    def get_staffing(self, roster_series: str) -> StaffScheduleEvidence:
        if roster_series != self._roster.series:
            raise ValueError("The requested roster series does not match this BambooHR schedule.")

        def read(deadline, token):
            with self._transaction() as db:
                db.execute("UPDATE staffing_poll SET issued = issued + 1 WHERE slot = 1")
                poll, = db.execute("SELECT issued FROM staffing_poll WHERE slot = 1").fetchone()
                posted = db.execute("SELECT shift_id FROM coverage_requests WHERE shift_id IS NOT NULL").fetchall()

            shifts = self._shifts(deadline, token, self._roster.window)
            claims = {
                ref: self._rows(deadline, token, _CLAIMS, filter=f"shiftId eq '{ref}'")
                for ref, in posted
                if ref in shifts and shifts[ref]["claimsRequireApproval"] is True
            }
            feed = self._clock_intervals(deadline, token)

            with self._transaction() as db:
                # Do not hold the history writer across network calls or append an older poll after a newer one.
                accepted = db.execute("UPDATE staffing_poll SET accepted = ? WHERE slot = 1 AND accepted < ?",
                                      (poll, poll))
                if not accepted.rowcount:
                    raise BambooHRError("A newer BambooHR staffing read has already completed.")
                snapshots, assigned, links = self._observations(db, shifts, claims)
                attendance = self._attendance(snapshots[-1], assigned, feed)
                self._deadline.remaining(deadline)
                return StaffScheduleEvidence(snapshots[0], snapshots[1:], attendance, links)

        return self._run(read)

    def post_open_shift(self, request: OpenShiftRequest) -> None:
        scope = self._roster.window
        if (request.location != self._roster.location or request.window.starts_at < scope.starts_at
                or request.window.ends_at > scope.ends_at or request.headcount > 999
                or not any((worker.role, worker.qualification) == (request.role, request.qualification)
                           for worker in self._workers.values())):
            raise ValueError("The coverage request is outside the configured BambooHR roster scope.")
        requirements = json.dumps(request.as_provider_message()["data"], sort_keys=True)
        marker = f"openPractice {request.correlation_id}"
        payload = {
            "scheduleId": self._roster.schedule_id, "name": marker, "status": "published",
            "color": "407A90", "timezone": self._roster.zone.key, "capacity": request.headcount,
            "claimable": True, "claimsRequireApproval": True, "employeeIds": [],
            "start": _wire_time(request.window.starts_at), "end": _wire_time(request.window.ends_at),
        }

        def post(deadline, token):
            with self._transaction() as db:
                saved = db.execute("SELECT requirements, shift_id FROM coverage_requests WHERE correlation = ?",
                                   (request.correlation_id,)).fetchone()
                if saved is None:
                    db.execute("INSERT INTO coverage_requests VALUES (?, ?, NULL)",
                               (request.correlation_id, requirements))
                elif saved[0] != requirements:
                    raise BambooHRError("This coverage reference is already reserved for different requirements.")
                elif saved[1] is not None:
                    return

            # Reserve before sending so a lost response can only lead to readback, never another POST.
            if saved is None:
                try:
                    row = self._request(deadline, token, _SHIFTS, payload=payload)
                except _BambooHRHTTPError as error:
                    # These responses reject the request before creating a shift.
                    if error.status in {400, 401, 403, 404, 422}:
                        with self._transaction() as db:
                            db.execute(
                                "DELETE FROM coverage_requests WHERE correlation = ? AND shift_id IS NULL",
                                (request.correlation_id,),
                            )
                    raise
            else:
                matches = [row for row in self._shifts(deadline, token, request.window).values()
                           if row.get("name") == marker]
                if len(matches) != 1:
                    raise BambooHRError("The coverage post is still unverified. Check the BambooHR schedule.")
                row, = matches
            shift_id = _uuid(row["id"])
            if (row["scheduleId"] != payload["scheduleId"] or row["status"] != "published"
                    or row["name"] != marker or self._window(row) != request.window
                    or row["claimable"] is not True or row["claimsRequireApproval"] is not True
                    or row["capacity"] != request.headcount):
                raise BambooHRError("BambooHR did not confirm the expected coverage post.")
            with self._transaction() as db:
                db.execute("UPDATE coverage_requests SET shift_id = ? WHERE correlation = ? "
                           "AND (shift_id IS NULL OR shift_id = ?)", (shift_id, request.correlation_id, shift_id))
                if db.execute("SELECT shift_id FROM coverage_requests WHERE correlation = ?",
                              (request.correlation_id,)).fetchone()[0] != shift_id:
                    raise BambooHRError("The coverage request has conflicting BambooHR shift references.")

        self._run(post)
