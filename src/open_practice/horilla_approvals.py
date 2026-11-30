"""Read a current approval export from an authorized attendance approver."""

from dataclasses import dataclass
from datetime import datetime

from open_practice.staffing_variance import TimeWindow


APPROVAL_CONTRACT = "openpractice-horilla-approvals/1.0"


@dataclass(frozen=True)
class ApprovedWorkSegment:
    location: str
    window: TimeWindow


@dataclass(frozen=True)
class AttendanceApproval:
    employee_id: int
    clock_span: TimeWindow
    approved_by: str
    worked_segments: tuple[ApprovedWorkSegment, ...]


def _window(starts_at, ends_at):
    return TimeWindow(datetime.fromisoformat(starts_at), datetime.fromisoformat(ends_at))


def read_approval_export(document, installation: str) -> dict[int, AttendanceApproval]:
    """Validate active approvals scoped to the configured Horilla installation."""
    if not isinstance(document, dict) or document.get("contract") != APPROVAL_CONTRACT:
        raise ValueError("Use an openPractice Horilla approval export.")
    if document.get("installation") != installation or not isinstance(document.get("approvals"), list):
        raise ValueError("The Horilla approval export must identify this installation.")

    approvals = {}
    for row in document["approvals"]:
        attendance_id, employee_id = row["attendance_id"], row["employee_id"]
        if (type(attendance_id) is not int or attendance_id < 1 or attendance_id in approvals
                or type(employee_id) is not int or employee_id < 1):
            raise ValueError("Invalid or duplicate Horilla approval identity.")
        approver = row["approved_by"]
        segments = row["worked_segments"]
        if not isinstance(approver, str) or not approver.strip() or not isinstance(segments, list):
            raise ValueError("The Horilla approval needs an approver and explicit worked segments.")
        span = _window(row["clock_in"], row["clock_out"])
        worked = []
        for segment in segments:
            location = segment["location"]
            if not isinstance(location, str) or not location.strip():
                raise ValueError("A Horilla worked segment needs a location.")
            interval = _window(segment["starts_at"], segment["ends_at"])
            if interval.starts_at < span.starts_at or interval.ends_at > span.ends_at:
                raise ValueError("A Horilla worked segment is outside the approved clock span.")
            worked.append(ApprovedWorkSegment(location, interval))
        worked.sort(key=lambda segment: segment.window.starts_at)
        if any(earlier.window.overlaps(later.window) for earlier, later in zip(worked, worked[1:])):
            raise ValueError("Segments within a Horilla approval overlap.")
        approvals[attendance_id] = AttendanceApproval(employee_id, span, approver, tuple(worked))
    return approvals
