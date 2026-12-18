"""Project saved Session Desk visits into the staffing engines."""

import json
from collections import defaultdict
from dataclasses import replace
from datetime import date, datetime, time, timedelta, timezone
from typing import NamedTuple
from zoneinfo import ZoneInfo

from open_practice.staff_schedule_provider import StaffScheduleEvidence
from open_practice.staffing_demand import BookedAppointment, StaffingWindow, calculate_demand, summarize_demand
from open_practice.staffing_variance import TimeWindow, assignment_gaps, compare_staffing


SCHEDULE_ZONE = ZoneInfo("America/Denver")
STAFFING_ROUTE = r"/api/staffing/([0-9]{4}-[0-9]{2}-[0-9]{2})"
STANDARD_VISIT = "standard"
PROCEDURE_VISIT = "procedure-rn-10"
LEGACY_VISIT_REQUIREMENTS = {
    STANDARD_VISIT: (),
    PROCEDURE_VISIT: (StaffingWindow("RN", "procedure-qualified", timedelta(), timedelta(minutes=10)),),
}
VISIT_REQUIREMENTS = LEGACY_VISIT_REQUIREMENTS.copy()
MICROSECOND = timedelta(microseconds=1)


def capture_staffing_windows(visit, day, slot):
    """Return the stored windows and their first and last local dates, inclusive."""
    windows = VISIT_REQUIREMENTS[visit]
    if not windows:
        return "[]", None, None
    snapshot = json.dumps([
        [window.role, window.qualification, window.start_offset // MICROSECOND,
         window.end_offset // MICROSECOND, window.headcount]
        for window in windows
    ])
    starts_at = _booking_start(day, slot).astimezone(timezone.utc)
    first = starts_at + min(window.start_offset for window in windows)
    # An exclusive end exactly at local midnight belongs to the preceding date.
    last = starts_at + max(window.end_offset for window in windows) - MICROSECOND
    return (snapshot, first.astimezone(SCHEDULE_ZONE).date().isoformat(),
            last.astimezone(SCHEDULE_ZONE).date().isoformat())


def _booked_windows(row):
    snapshot = dict(row).get("staffing_windows")
    if not snapshot:
        # Earlier bookings used these fixed, shipped definitions.
        return LEGACY_VISIT_REQUIREMENTS[row["visit_type"] or STANDARD_VISIT]
    return tuple(
        StaffingWindow(role, qualification, timedelta(microseconds=start),
                       timedelta(microseconds=end), headcount)
        for role, qualification, start, end, headcount in json.loads(snapshot)
    )


def visit_type(values):
    value = values.get("visit_type", STANDARD_VISIT)
    if not isinstance(value, str) or value not in VISIT_REQUIREMENTS:
        raise ValueError("Choose a visit type.")
    if VISIT_REQUIREMENTS[value]:
        starts = _booking_start(values["day"], values["time"])
        if starts.astimezone(timezone.utc).astimezone(SCHEDULE_ZONE) != starts:
            raise ValueError("Choose a time that exists in Mountain Time on the appointment date.")
    return value


def staffing_date(value):
    try:
        day = date.fromisoformat(value)
        if date.min < day < date.max:
            return day
    except ValueError:
        pass
    raise ValueError("Choose a valid staffing date.")


def _booking_start(day, slot):
    return datetime.combine(date.fromisoformat(str(day)), time.fromisoformat(slot), SCHEDULE_ZONE)


def _staffing_timestamp(instant):
    local = instant.astimezone(SCHEDULE_ZONE)
    precision = "auto" if local.second or local.microsecond else "minutes"
    return local.isoformat(timespec=precision)


def _intervals(rows):
    return [{
        "role": row.role, "qualification": row.qualification, "headcount": row.headcount,
        "starts_at": _staffing_timestamp(row.starts_at),
        "ends_at": _staffing_timestamp(row.ends_at),
        "staff_minutes": row.staff_minutes, "booking_ids": list(row.booking_ids),
    } for row in rows]


def _half_hour_demand(intervals, period):
    buckets = []
    start = period.starts_at
    while start < period.ends_at:
        end = min(start + timedelta(minutes=30), period.ends_at)
        for row in summarize_demand(intervals, start, end):
            buckets.append({
                "role": row.role, "qualification": row.qualification,
                "starts_at": _staffing_timestamp(row.starts_at),
                "ends_at": _staffing_timestamp(row.ends_at),
                "peak_headcount": row.peak_headcount, "staff_minutes": row.staff_minutes,
            })
        start = end
    return buckets


class AdjacentRosters(NamedTuple):
    current: StaffScheduleEvidence
    others: tuple[StaffScheduleEvidence, ...]


def _adjacent_attendance_applies(adjacent, period):
    if any(row.window.overlaps(period) for row in adjacent.current.assignments):
        return True
    attendance = adjacent.attendance
    if attendance is None:
        return False
    if any(row.window.overlaps(period) for row in attendance.worked_intervals):
        return True
    # openHR reconciles historical shifts, even when a missing clock-out prevents a worked interval.
    return bool(attendance.unresolved_exceptions) and any(
        row.window.overlaps(period)
        for snapshot in (adjacent.published, *adjacent.revisions) for row in snapshot.assignments
    )


def _day_coverage(location, demand, period, group):
    """Compare adjacent series without changing either published or confirmed history."""
    rosters = (group.current, *group.others)
    for roster in rosters:
        if any(item.location != location for plan in (roster.published, *roster.revisions)
               for item in plan.assignments):
            return None
        if roster.attendance is not None and (
            roster.attendance.roster_reference != roster.current.reference
            or any(item.location != location for item in roster.attendance.worked_intervals)
        ):
            return None

    def gaps(assignments):
        return _intervals(assignment_gaps(demand, assignments, period))

    reports = [group.current.attendance]
    reports.extend(row.attendance for row in group.others if _adjacent_attendance_applies(row, period))
    approved = exceptions = None
    try:
        if all(report is not None for report in reports):
            approved = gaps(a for report in reports for a in report.worked_intervals)
            exceptions = sum(len(report.unresolved_exceptions) for report in reports)
        return {
            "published": gaps(a for roster in rosters for a in roster.published.assignments),
            "revised": gaps(a for roster in rosters for a in roster.current.assignments),
            "approved": approved, "unresolved_attendance_exceptions": exceptions,
        }
    except ValueError:
        # A worker appearing in overlapping series cannot be counted twice.
        return None


def _coverage(location, demand, period, evidence):
    if evidence is None:
        return None
    if isinstance(evidence, AdjacentRosters):
        return _day_coverage(location, demand, period, evidence)
    assignments = [row for snapshot in (evidence.published, *evidence.revisions) for row in snapshot.assignments]
    if evidence.attendance is not None:
        assignments.extend(evidence.attendance.worked_intervals)
    if any(row.location != location for row in assignments):
        return None
    report = compare_staffing(
        demand, evidence.published, period=period, revisions=evidence.revisions, attendance=evidence.attendance,
    )
    return {
        "published": _intervals(report.published_gaps),
        "revised": _intervals(report.revised_gaps),
        "approved": (_intervals(report.approved_attendance_gaps)
                     if report.approved_attendance_gaps is not None else None),
        "unresolved_attendance_exceptions": (len(report.attendance.unresolved_exceptions)
                                             if report.attendance is not None else None),
    }


def staffing_report(bookings, day, read_evidence=None):
    """Use the same booking intervals for demand and any available provider evidence."""
    period = TimeWindow(datetime.combine(day, time.min, SCHEDULE_ZONE),
                        datetime.combine(day + timedelta(days=1), time.min, SCHEDULE_ZONE))
    clock_change = period.ends_at - period.starts_at != timedelta(days=1)
    locations = defaultdict(list)
    for interval in demand_for_bookings(bookings):
        start, end = max(interval.starts_at, period.starts_at), min(interval.ends_at, period.ends_at)
        if start < end:
            locations[interval.location].append(replace(interval, starts_at=start, ends_at=end))
    return [{
        "location": location,
        "clock_change": clock_change,
        "demand": _intervals(intervals),
        "half_hour_demand": _half_hour_demand(intervals, period),
        "coverage": _coverage(location, intervals, period, read_evidence(location, day) if read_evidence else None),
    } for location, intervals in locations.items()]


def demand_for_bookings(bookings):
    """Project saved Session Desk fields using the configured visit requirements."""
    candidates = []
    for row in bookings:
        windows = _booked_windows(row)
        if windows:
            starts = _booking_start(row["day"], row["slot"])
            candidates.append(BookedAppointment(str(row["name"]), row["location"], starts, windows))

    return calculate_demand(candidates)
