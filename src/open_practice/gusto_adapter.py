"""Attach eligible Gusto timesheet approvals to a scheduler's roster evidence."""

import re
from collections import defaultdict
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from uuid import UUID

from open_practice.staff_schedule_provider import StaffScheduleEvidence
from open_practice.staffing_variance import (
    ApprovedAttendance, StaffingAssignment, TimeWindow, overlapping_assignment_references,
)


_HOUR_MICROSECONDS = Decimal(3_600_000_000)
_MICROSECOND = timedelta(microseconds=1)
# The API examples report classified hours in thousandths of an hour.
_ROUNDING_PER_ENTRY = Decimal("0.0005")
_PAY_CLASSES = {"Regular", "Overtime", "Double overtime"}


@dataclass(frozen=True)
class GustoWorker:
    staff_id: str
    role: str
    qualification: str
    site_job_uuid: str

    def __post_init__(self):
        if any(not isinstance(value, str) or not value.strip()
               for value in (self.staff_id, self.role, self.qualification)):
            raise ValueError("A Gusto worker mapping needs a workforce reference, role and qualification.")
        object.__setattr__(self, "site_job_uuid", str(UUID(self.site_job_uuid)))


def _timestamp(value):
    timestamp = datetime.fromisoformat(value)
    if timestamp.utcoffset() is None:
        raise ValueError("A Gusto timesheet timestamp must include its UTC offset.")
    return timestamp.astimezone(timezone.utc)


def _classified_hours(entries):
    if not isinstance(entries, list) or not entries:
        raise ValueError("The timesheet must report classified hours.")
    total = Decimal(0)
    for entry in entries:
        hours = entry["hours_worked"]
        if (entry["pay_classification"] not in _PAY_CLASSES or not isinstance(hours, str)
                or not re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", hours)):
            raise ValueError("Invalid Gusto classified hours.")
        total += Decimal(hours)
    return total


@dataclass(frozen=True)
class _JobWork:
    staff_id: str
    window: TimeWindow
    continuous: bool


def _reported_window(row, scope):
    starts = _timestamp(row["shift_started_at"])
    if starts >= scope.ends_at:
        return None
    ends = _timestamp(row["shift_ended_at"]) if row.get("shift_ended_at") is not None else None
    if ends is not None and ends <= scope.starts_at:
        return None
    return TimeWindow(starts, ends or scope.ends_at)


def _approved_work(row, staff_id, window, scope):
    entries = row["entries"]
    hours = _classified_hours(entries)
    if hours == 0:
        return None
    elapsed = Decimal((window.ends_at - window.starts_at) // _MICROSECOND) / _HOUR_MICROSECONDS
    tolerance = _ROUNDING_PER_ENTRY * len(entries)
    if hours - elapsed > tolerance:
        raise ValueError("Classified work exceeds the timesheet interval.")
    clipped = TimeWindow(max(window.starts_at, scope.starts_at), min(window.ends_at, scope.ends_at))
    # A positive total with an unplaced break cannot establish continuous coverage.
    # Its interval still makes any overlapping work for this employee ambiguous.
    return _JobWork(staff_id, clipped, elapsed - hours <= tolerance)


class GustoAttendanceAdapter:
    """Read approved work for one clinic and preserve the scheduler's plan."""

    def __init__(self, client, *, roster_series, location, window, workers):
        if any(not isinstance(value, str) or not value.strip() for value in (roster_series, location)):
            raise ValueError("Gusto attendance needs a roster series and site.")
        self._workers = {str(UUID(employee)): worker for employee, worker in workers.items()}
        if (not self._workers or len(self._workers) != len(workers)
                or len({worker.staff_id for worker in self._workers.values()}) != len(self._workers)):
            raise ValueError("Map company employee UUIDs to distinct workforce references.")
        self._client = client
        self._series = roster_series
        self._location = location
        self._window = window

    def reconcile(self, roster_series: str, evidence: StaffScheduleEvidence) -> StaffScheduleEvidence:
        """Use Gusto as the selected attendance source for a scheduler's site."""
        if roster_series != self._series or any(
            assignment.location != self._location
            for snapshot in (evidence.published, *evidence.revisions)
            for assignment in snapshot.assignments
        ):
            raise ValueError("The scheduler evidence does not match the configured Gusto roster and site.")
        return replace(evidence, attendance=self._attendance(evidence.current))

    def _attendance(self, current):
        scope = self._window
        reported = defaultdict(list)
        candidates = []
        local = {}
        unresolved = set()
        has_approved = False

        for ref, row in self._client.time_sheets().items():
            if row.get("entity_type") != "Employee":
                continue
            try:
                employee, job = row["entity_uuid"], row["job_uuid"]
                if not isinstance(employee, str) or not isinstance(job, str):
                    continue
                worker = self._workers[str(UUID(employee))]
                site_job = str(UUID(job)) == worker.site_job_uuid
            except (KeyError, ValueError):
                continue
            approved = row.get("status") == "approved" and row.get("shift_ended_at") is not None
            if not site_job and not approved:
                continue
            reference = f"gusto/time-sheet/{ref}"
            try:
                window = _reported_window(row, scope)
                if window is None:
                    continue
                if site_job:
                    reported[worker.staff_id].append(window)
                    if not approved:
                        unresolved.add(reference)
                        continue
                    has_approved = True
                worked = _approved_work(row, worker.staff_id, window, scope)
            except (ArithmeticError, KeyError, TypeError, ValueError):
                if site_job:
                    unresolved.add(reference)
                continue
            if worked is None:
                continue
            # Approved work at another job can invalidate local credit, never supply it.
            candidates.append((reference, worked))
            if site_job:
                if not worked.continuous:
                    unresolved.add(reference)
                    continue
                local[reference] = StaffingAssignment(
                    worker.staff_id, self._location, worker.role, worker.qualification, worked.window,
                )

        if not has_approved:
            return None
        for assignment in current.assignments:
            if assignment.window.overlaps(scope) and not any(
                window.overlaps(assignment.window) for window in reported[assignment.staff_id]
            ):
                unresolved.add(f"scheduled/{assignment.staff_id}/{assignment.window.starts_at.isoformat()}")
        candidates.sort(key=lambda row: (row[1].staff_id, row[1].window.starts_at, row[0]))
        conflicts = overlapping_assignment_references(candidates)
        unresolved.update(conflicts.intersection(local))
        return ApprovedAttendance(
            current.reference,
            tuple(local[ref] for ref, _ in candidates if ref in local and ref not in conflicts),
            tuple(sorted(unresolved)),
        )
