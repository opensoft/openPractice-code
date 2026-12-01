"""Read manager-approved ADP Workforce Now Team Time Cards for staffing."""

import json
import re
import ssl
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta, tzinfo
from decimal import Decimal
from http.client import HTTPException
from urllib.error import HTTPError
from urllib.parse import urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, HTTPSHandler, Request, build_opener

from open_practice.feed_deadline import FeedDeadline
from open_practice.staff_schedule_provider import StaffScheduleEvidence
from open_practice.staffing_variance import (
    ApprovedAttendance, StaffingAssignment, TimeWindow, overlapping_assignment_references,
)


_GATEWAYS = {"https://api.adp.com", "https://uat-api.adp.com"}
_BODY_LIMIT = 4 * 1024 * 1024
_IDENTIFIER = re.compile(r"[A-Za-z0-9._~-]{1,128}")
_DURATION = re.compile(r"P(?:([0-9]{1,6})D)?(?:T(?:([0-9]{1,6})H)?(?:([0-9]{1,6})M)?(?:([0-9]{1,6}(?:\.[0-9]{1,6})?)S)?)?")
_TICK = timedelta(microseconds=1)


class ADPAttendanceError(RuntimeError):
    """The ADP attendance feed is unavailable or invalid."""


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _id(value):
    if not isinstance(value, str) or not _IDENTIFIER.fullmatch(value):
        raise ValueError("Invalid ADP reference.")
    return value


def _code(record, field):
    code = record.get(field)
    value = code.get("codeValue") if isinstance(code, dict) else None
    return value if isinstance(value, str) else ""


def _time_duration(value):
    match = _DURATION.fullmatch(value) if isinstance(value, str) else None
    if match is None or not any(match.groups()) or value.endswith("T"):
        raise ValueError("ADP must provide an exact work duration.")
    days, hours, minutes, seconds = match.groups()
    return timedelta(
        days=int(days or 0), hours=int(hours or 0), minutes=int(minutes or 0),
        microseconds=int(Decimal(seconds or 0) * 1_000_000),
    )


@dataclass(frozen=True)
class ADPWorker:
    staff_id: str
    role: str
    qualification: str

    def __post_init__(self):
        if any(not isinstance(value, str) or not value.strip()
               for value in (self.staff_id, self.role, self.qualification)):
            raise ValueError("Map an ADP position to a staff ID, role, and qualification.")


class ADPAttendanceAdapter:
    """Attach ADP as-built evidence to a site roster supplied by a scheduler."""

    def __init__(
        self, token_provider: Callable[[], str], *,
        organization_oid: str, manager_oid: str, custom_filter: str,
        roster_series: str, location: str, window: TimeWindow, clock_zone: tzinfo,
        pay_period_start: date, workers: Mapping[tuple[str, str], ADPWorker],
        allocation_sites: Mapping[str, str], working_codes: set[str],
        allocation_type: str = "COST_NUMBER", realm: str = "ISI", sor: str | None = None,
        origin: str = "https://api.adp.com", tls_context: ssl.SSLContext | None = None,
        timeout: float = 10,
    ):
        target = urlsplit(origin)
        loopback = (
            target.scheme == "http" and target.hostname in ("127.0.0.1", "::1", "localhost")
            and not (target.username or target.password or target.path or target.query or target.fragment)
        )
        if origin not in _GATEWAYS and not loopback:
            raise ValueError("Use the Workforce Now API gateway or a loopback test origin.")
        if not loopback and (tls_context is None or not tls_context.check_hostname
                             or tls_context.verify_mode != ssl.CERT_REQUIRED):
            raise ValueError("Provide a verifying ADP mutual TLS context with the client certificate loaded.")
        if not callable(token_provider) or type(timeout) not in (float, int) or not 0 < timeout <= 86_400:
            raise ValueError("Configure the ADP token supplier and a finite positive read timeout.")
        for value in (roster_series, location, custom_filter):
            if not isinstance(value, str) or not value.strip():
                raise ValueError("Configure an ADP roster series, site and tenant team filter.")
        if not isinstance(clock_zone, tzinfo) or type(pay_period_start) is not date:
            raise ValueError("Configure the ADP timecard zone and pay period start date.")
        self._zone = clock_zone
        self._first_day = window.starts_at.astimezone(clock_zone).date()
        self._last_day = (window.ends_at - _TICK).astimezone(clock_zone).date()
        if pay_period_start > self._first_day:
            raise ValueError("The selected ADP pay period starts after the reporting window.")
        self._workers = {(_id(associate), _id(position)): worker
                         for (associate, position), worker in workers.items()}
        if not self._workers or any(not isinstance(worker, ADPWorker) for worker in self._workers.values()):
            raise ValueError("Map ADP associate and position IDs to openPractice staff.")
        self._associates = {associate for associate, _ in self._workers}
        self._sites = {_id(code): site for code, site in allocation_sites.items()}
        self._working_codes = frozenset(_id(code) for code in working_codes)
        if (not self._working_codes or not self._sites
                or any(not isinstance(site, str) or not site.strip() for site in self._sites.values())):
            raise ValueError("Map approved ADP work codes and entry allocations for this connection.")
        self._type = _id(allocation_type)
        self._token_provider = token_provider
        self._opener = build_opener(_NoRedirect, HTTPSHandler(context=tls_context))
        self._deadline = FeedDeadline(timeout, ADPAttendanceError, "ADP attendance")
        self._headers = {
            "Accept": "application/json", "roleCode": "manager", "associateoid": _id(manager_oid),
            "orgoid": _id(organization_oid), "realm": _id(realm),
        }
        if sor is not None:
            self._headers["SOR"] = _id(sor)
        query = urlencode({
            "$expand": "dayEntries", "$filter": f"timeCards/timePeriod/startDate eq '{pay_period_start}'",
            "$top": 100, "customFilter": custom_filter, "visibilityCode": "Public",
        })
        self._url = f"{origin}/time/v2/workers/{manager_oid}/team-time-cards?{query}"
        self._series, self._location, self._window = roster_series, location, window
        self._period_start = pay_period_start

    def _team_cards(self, deadline):
        try:
            token = self._token_provider()
        except Exception:
            raise ADPAttendanceError("The ADP access token is unavailable.") from None
        if not isinstance(token, str) or not re.fullmatch(r"[A-Za-z0-9._~+/-]+=*", token):
            raise ADPAttendanceError("The ADP access token is unavailable.")
        request = Request(self._url, headers={**self._headers, "Authorization": f"Bearer {token}"})
        try:
            with self._opener.open(request, timeout=self._deadline.remaining(deadline)) as response:
                if response.status != 200:
                    raise ADPAttendanceError("ADP did not return a complete team timecard response.")
                body = bytearray()
                while len(body) <= _BODY_LIMIT:
                    self._deadline.remaining(deadline)
                    chunk = response.read1(min(64 * 1024, _BODY_LIMIT + 1 - len(body)))
                    if not chunk:
                        break
                    body.extend(chunk)
            if len(body) > _BODY_LIMIT:
                raise ADPAttendanceError("The ADP attendance response exceeded its size limit.")
            document = json.loads(body)
            teams, meta = document["teamTimeCards"], document["meta"]
            total, sequence = meta["totalNumber"], meta.get("startSequence", 0)
            if (not isinstance(teams, list) or type(total) is not int or total != len(teams)
                    or type(sequence) is not int or sequence != 0):
                raise ADPAttendanceError("ADP did not return a complete team timecard response.")
            if meta["completeIndicator"] is not True and (teams or meta["completeIndicator"] is not False):
                raise ADPAttendanceError("ADP returned an incomplete team timecard collection.")
            return teams
        except HTTPError as error:
            with error:
                raise ADPAttendanceError(f"ADP Team Time Cards returned HTTP {error.code}.") from None
        except (OSError, HTTPException):
            raise ADPAttendanceError("Could not reach ADP Team Time Cards.") from None
        except (KeyError, TypeError, ValueError, RecursionError):
            raise ADPAttendanceError("ADP returned malformed team timecard data.") from None

    def reconcile(self, roster_series: str, evidence: StaffScheduleEvidence) -> StaffScheduleEvidence:
        if roster_series != self._series or any(
            assignment.location != self._location for snapshot in (evidence.published, *evidence.revisions)
            for assignment in snapshot.assignments
        ):
            raise ValueError("The scheduler evidence does not match the ADP roster and site.")
        return self._deadline.run(lambda deadline: replace(
            evidence, attendance=self._attendance(evidence.current, deadline),
        ))

    def _attendance(self, current, deadline):
        candidates, unresolved, seen = [], set(), set()
        has_approval = False
        for group in self._team_cards(deadline):
            self._deadline.remaining(deadline)
            try:
                associate = _id(group["associateOID"])
                if associate not in self._associates:
                    continue
                cards = group["timeCards"]
                if not isinstance(cards, list):
                    raise ValueError
                for card in cards:
                    key = associate, _id(card["positionID"])
                    if _id(card["associateOID"]) != associate:
                        raise ValueError
                    worker = self._workers.get(key)
                    if worker is None:
                        continue
                    card_id = _id(card["timeCardID"])
                    if (key, card_id) in seen:
                        raise ValueError
                    seen.add((key, card_id))
                    if self._card(card, worker, f"adp/timecard/{associate}/{key[1]}/{card_id}", candidates, unresolved):
                        has_approval = True
            except (KeyError, TypeError, ValueError, AttributeError, OverflowError):
                raise ADPAttendanceError("ADP returned inconsistent identities, dates, or timecard data.") from None
        if not has_approval:
            return None
        candidates.sort(key=lambda item: (item[1].staff_id, item[1].window.starts_at, item[0]))
        conflicts = overlapping_assignment_references(candidates)
        local = [(key, item) for key, item in candidates if item.location == self._location]
        unresolved.update(key for key, _ in local if key in conflicts)
        work = tuple(item for key, item in local if key not in conflicts)
        for assignment in current.assignments:
            if assignment.window.overlaps(self._window) and not any(
                item.staff_id == assignment.staff_id and item.window.overlaps(assignment.window) for item in work
            ):
                unresolved.add(f"scheduled/{assignment.staff_id}/{assignment.window.starts_at.isoformat()}")
        return ApprovedAttendance(current.reference, work, tuple(sorted(unresolved)))

    def _card(self, card, worker, reference, candidates, unresolved):
        period = card["timePeriod"]
        start, end = date.fromisoformat(period["startDate"]), date.fromisoformat(period["endDate"])
        if start != self._period_start or end < self._last_day:
            raise ValueError("ADP returned a timecard outside the requested pay period.")
        cutoff = card.get("timeCardApprovalTillDate")
        approved_through = date.fromisoformat(cutoff) if cutoff is not None else end
        if not start <= approved_through <= end:
            raise ValueError("ADP returned an invalid partial approval date.")
        if (_code(card, "reviewStatusCode").casefold() != "managerapproved"
                or _code(card, "processingStatusCode").casefold() != "processed"
                or card.get("exceptionsIndicator", False) is not False
                or approved_through < self._first_day):
            unresolved.add(reference)
            return False
        days = card["dayEntries"]
        if not isinstance(days, list):
            raise ValueError
        entries_seen = set()
        for day in days:
            day_date = date.fromisoformat(day["entryDate"])
            entries = day.get("timeEntries", [])
            if not start <= day_date <= end or not isinstance(entries, list):
                raise ValueError
            for entry in entries:
                if _code(entry, "entryCode") not in self._working_codes:
                    continue
                entry_id = _id(entry["entryID"])
                if entry_id in entries_seen:
                    raise ValueError("Duplicate ADP time entry.")
                entries_seen.add(entry_id)
                entry_ref = f"{reference}/{entry_id}"
                assignment = self._entry(entry, worker, day_date, approved_through, entry_ref, unresolved)
                if assignment is not None:
                    candidates.append((entry_ref, assignment))
        return True

    def _entry(self, row, worker, day, approved_through, reference, unresolved):
        try:
            if (_code(row, "entryTypeCode") != "timePairEntry"
                    or date.fromisoformat(row["entryDate"]) != day):
                raise ValueError
            start = datetime.fromisoformat(row["startPeriod"]["startDateTime"])
            end = datetime.fromisoformat(row["endPeriod"]["endDateTime"])
            interval = TimeWindow(start, end)
            if not interval.overlaps(self._window):
                return None
            start_day = interval.starts_at.astimezone(self._zone).date()
            end_day = (interval.ends_at - _TICK).astimezone(self._zone).date()
            if (max(day, start_day, end_day) > approved_through
                    or row.get("breaks") or row.get("exceptions")
                    or row["startPeriod"].get("exceptions") or row["endPeriod"].get("exceptions")
                    or ("reviewStatusCode" in row and _code(row, "reviewStatusCode").casefold() != "managerapproved")
                    or _time_duration(row["timeDuration"]) != interval.ends_at - interval.starts_at):
                raise ValueError
            allocations = row["laborAllocations"]
            if not isinstance(allocations, list):
                raise ValueError
            sites = {self._sites.get(_code(item, "allocationCode")) for item in allocations
                     if _code(item, "allocationTypeCode") == self._type}
            if len(sites) != 1 or None in sites:
                raise ValueError
            site, = sites
        except (KeyError, TypeError, ValueError, AttributeError, OverflowError):
            unresolved.add(reference)
            return None
        return StaffingAssignment(worker.staff_id, site, worker.role, worker.qualification, TimeWindow(
            max(interval.starts_at, self._window.starts_at), min(interval.ends_at, self._window.ends_at),
        ))
