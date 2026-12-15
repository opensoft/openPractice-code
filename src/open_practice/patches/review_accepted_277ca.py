"""Flag historical claim acceptances that no longer verify against the saved reports."""

import frappe

from open_practice.open_practice.doctype.openpractice_claim_batch.openpractice_claim_batch import (
    _read_released_payload,
    _verified_reports,
)


def _verified_acceptance(batch):
    if (not batch.portal_reference or not batch.phi_snapshot_ref or not batch.file_sha256
            or batch.file_sha256 != batch.upload_file_sha256):
        return False
    try:
        reports, claims = _verified_reports(batch, _read_released_payload(batch))
    except (frappe.DoesNotExistError, frappe.ValidationError):
        return False
    report = reports.get("277CA")
    return (report is not None and report.scope == "claim" and report.status == "Accepted"
            and reports["999"].status == batch.file_ack and len(claims) == batch.claim_count)


def execute():
    kind = "OpenPractice Claim Batch"
    for name in frappe.get_all(kind, filters={"docstatus": 1, "portal_result": "Accepted"}, pluck="name"):
        batch = frappe.get_doc(kind, name, for_update=True)
        if batch.docstatus != 1 or batch.portal_result != "Accepted":
            continue
        if batch.claim_ack != "Accepted" or not _verified_acceptance(batch):
            # Supersede only the derived summary. Retain the 999 and every original report byte.
            frappe.db.set_value(kind, name, {
                "claim_ack": "Review required", "portal_result": "Review required",
            }, update_modified=False)
