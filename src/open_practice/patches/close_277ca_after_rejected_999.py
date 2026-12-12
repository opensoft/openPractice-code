"""Close the downstream claim status for previously verified 999 rejections."""

import frappe

from open_practice.open_practice.doctype.openpractice_claim_batch.openpractice_claim_batch import (
    _read_released_payload,
    _recorded_acknowledgments,
)


def execute():
    batch_type = "OpenPractice Claim Batch"
    candidates = frappe.get_all(
        batch_type, filters={"docstatus": 1, "file_ack": "Rejected", "claim_ack": "Pending"},
        pluck="name",
    )
    for name in candidates:
        batch = frappe.get_doc(batch_type, name, for_update=True)
        if (not batch.portal_reference or not batch.phi_snapshot_ref or not batch.file_sha256
                or batch.upload_file_sha256 != batch.file_sha256):
            continue
        try:
            reports = _recorded_acknowledgments(batch, _read_released_payload(batch))
        except (frappe.DoesNotExistError, frappe.ValidationError):
            # Leave unverifiable historical evidence for review.
            continue
        file_report = reports.get("999")
        if file_report and file_report.status == "Rejected":
            frappe.db.set_value(batch_type, name, "claim_ack", "Not generated", update_modified=False)
