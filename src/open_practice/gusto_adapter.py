"""Attach eligible Gusto timesheet approvals to a scheduler's roster evidence."""

import re
from collections import defaultdict
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from uuid import UUID

from open_practice.staff_schedule_provider import StaffScheduleEvidence
from open_practice.staffing_variance import ApprovedAttendance, StaffingAssignment, TimeWindow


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


def _overlapping_references(candidates):
    conflicts = set()
    longest = {}
    for ref, assignment in candidates:
        earlier = longest.get(assignment.staff_id)
        if earlier and earlier[1].overlaps(assignment.window):
            conflicts.update((earlier[0], ref))
        if earlier is None or earlier[1].ends_at < assignment.window.ends_at:
            longest[assignment.staff_id] = ref, assignment.window
    return conflicts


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
        unresolved = set()
        has_approved = False

        for ref, row in self._client.time_sheets().items():
            if row.get("entity_type") != "Employee" or not isinstance(row.get("entity_uuid"), str):
                continue
            worker = self._workers.get(row["entity_uuid"].lower())
            if worker is None:
                continue
            job = row.get("job_uuid")
            site_job_matches = isinstance(job, str) and job.lower() == worker.site_job_uuid
            if isinstance(job, str) and job and not site_job_matches:
                continue
            reference = f"gusto/time-sheet/{ref}"
            try:
                starts = _timestamp(row["shift_started_at"])
                if starts >= scope.ends_at:
                    continue
                ends = _timestamp(row["shift_ended_at"]) if row.get("shift_ended_at") is not None else None
                if ends is not None and ends <= scope.starts_at:
                    continue
                window = TimeWindow(starts, ends or scope.ends_at)
            except (KeyError, TypeError, ValueError):
                unresolved.add(reference)
                continue
            reported[worker.staff_id].append(window)
            if not site_job_matches or row.get("status") != "approved" or ends is None:
                unresolved.add(reference)
                continue
            has_approved = True
            try:
                entries = row["entries"]
                hours = _classified_hours(entries)
            except (ArithmeticError, KeyError, TypeError, ValueError):
                unresolved.add(reference)
                continue
            if hours == 0:
                continue
            elapsed = Decimal((ends - starts) // _MICROSECOND) / _HOUR_MICROSECONDS
            if abs(hours - elapsed) > _ROUNDING_PER_ENTRY * len(entries):
                # The total alone cannot place a break or missing work on the timeline.
                unresolved.add(reference)
                continue
            clipped = TimeWindow(max(starts, scope.starts_at), min(ends, scope.ends_at))
            candidates.append((reference, StaffingAssignment(
                worker.staff_id, self._location, worker.role, worker.qualification, clipped,
            )))

        if not has_approved:
            return None
        for assignment in current.assignments:
            if assignment.window.overlaps(scope) and not any(
                window.overlaps(assignment.window) for window in reported[assignment.staff_id]
            ):
                unresolved.add(f"scheduled/{assignment.staff_id}/{assignment.window.starts_at.isoformat()}")
        candidates.sort(key=lambda row: (row[1].staff_id, row[1].window.starts_at, row[0]))
        conflicts = _overlapping_references(candidates)
        unresolved.update(conflicts)
        return ApprovedAttendance(
            current.reference,
            tuple(assignment for reference, assignment in candidates if reference not in conflicts),
            tuple(sorted(unresolved)),
        )
