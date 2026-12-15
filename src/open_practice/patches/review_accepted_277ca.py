"""Hold older 277CA results with unassigned statuses without reconstructing an 837P."""

from hashlib import sha256

import frappe

from open_practice.novitas_ack import check_saved_277ca_layout
from open_practice.open_practice.doctype.openpractice_claim_batch.openpractice_claim_batch import _decode_x12_report


def _matches_layout(batch):
    rows = frappe.db.get_values(
        "OpenPractice Claim Acknowledgment", {"submission": batch.name, "report_type": "277CA"},
        ["report_base64", "report_sha256", "scope", "status", "portal_reference", "outbound_sha256"],
        as_dict=True, for_update=True,
    )
    if len(rows) != 1:
        return False
    row = rows[0]
    if (not batch.portal_reference or row.portal_reference != batch.portal_reference
            or not batch.file_sha256 or row.outbound_sha256 != batch.file_sha256
            or batch.file_sha256 != batch.upload_file_sha256
            or row.status != batch.claim_ack or row.status != batch.portal_result):
        return False
    try:
        raw = _decode_x12_report(row.report_base64)
        check_saved_277ca_layout(raw, scope=row.scope, claim_count=batch.claim_count)
    except ValueError:
        return False
    return sha256(raw).hexdigest() == row.report_sha256


def execute():
    kind = "OpenPractice Claim Batch"
    # A rejected batch can still contain accepted claims. Exclude file-only rejections.
    outcomes = ["Accepted", "Rejected"]
    filters = {"docstatus": 1, "claim_ack": ["in", outcomes]}
    fields = ["name", "docstatus", "claim_ack", "portal_result", "claim_count",
              "portal_reference", "file_sha256", "upload_file_sha256"]
    for name in frappe.get_all(kind, filters=filters, pluck="name"):
        batch = frappe.db.get_value(kind, name, fields, as_dict=True, for_update=True)
        if not batch or batch.docstatus != 1 or batch.claim_ack not in outcomes:
            continue
        if not _matches_layout(batch):
            # Supersede only the derived summary. Retain the 999 and every original report byte.
            frappe.db.set_value(kind, name, {
                "claim_ack": "Review required", "portal_result": "Review required",
            }, update_modified=False)
