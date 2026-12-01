"""Read a current approval export from an authorized Horilla attendance approver."""

from open_practice.attendance_approvals import ApprovedWorkSegment, AttendanceApproval, read_approval_rows


APPROVAL_CONTRACT = "openpractice-horilla-approvals/1.0"
__all__ = ["APPROVAL_CONTRACT", "ApprovedWorkSegment", "AttendanceApproval", "read_approval_export"]


def read_approval_export(document, installation: str) -> dict[int, AttendanceApproval]:
    """Validate active approvals scoped to the configured Horilla installation."""
    if not isinstance(document, dict) or document.get("contract") != APPROVAL_CONTRACT:
        raise ValueError("Use an openPractice Horilla approval export.")
    if document.get("installation") != installation or not isinstance(document.get("approvals"), list):
        raise ValueError("The Horilla approval export must identify this installation.")
    return read_approval_rows(document["approvals"])
