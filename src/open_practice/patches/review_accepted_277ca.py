"""Flag historical claim decisions that no longer verify against the saved reports."""

import frappe

from open_practice.open_practice.doctype.openpractice_claim_batch.openpractice_claim_batch import (
    _read_released_payload,
    _verified_reports,
)


def _verified_outcome(batch):
    if (not batch.portal_reference or not batch.phi_snapshot_ref or not batch.file_sha256
            or batch.file_sha256 != batch.upload_file_sha256):
        return False
    try:
        reports, _ = _verified_reports(batch, _read_released_payload(batch))
    except (frappe.DoesNotExistError, frappe.ValidationError):
        return False
    report = reports.get("277CA")
    return (report is not None and report.status == batch.claim_ack == batch.portal_result
            and reports["999"].status == batch.file_ack)


def execute():
    kind = "OpenPractice Claim Batch"
    # A rejected batch can still contain accepted claims. Exclude file-only rejections.
    outcomes = ["Accepted", "Rejected"]
    filters = {"docstatus": 1, "claim_ack": ["in", outcomes]}
    for name in frappe.get_all(kind, filters=filters, pluck="name"):
        batch = frappe.get_doc(kind, name, for_update=True)
        if batch.docstatus != 1 or batch.claim_ack not in outcomes:
            continue
        if not _verified_outcome(batch):
            # Supersede only the derived summary. Retain the 999 and every original report byte.
            frappe.db.set_value(kind, name, {
                "claim_ack": "Review required", "portal_result": "Review required",
            }, update_modified=False)
