"""Retain former manual entries without treating them as report evidence."""

import json

import frappe


def execute():
    batch_type = "OpenPractice Claim Batch"
    for row in frappe.get_all(
        batch_type, filters={"docstatus": 1, "legacy_ack_status": ["is", "not set"]},
        fields=["name", "portal_reference", "file_ack", "claim_ack", "portal_result"],
    ):
        if not any(status and status != "Pending" for status in (row.file_ack, row.claim_ack)):
            continue
        if frappe.db.exists("OpenPractice Claim Acknowledgment", {"submission": row.name}):
            continue
        frappe.db.set_value(batch_type, row.name, {
            "legacy_ack_status": json.dumps({
                "file_ack": row.file_ack, "claim_ack": row.claim_ack, "portal_result": row.portal_result,
            }, separators=(",", ":")),
            "file_ack": "Pending",
            "claim_ack": "Pending",
            "portal_result": "Awaiting acknowledgments" if row.portal_reference else "Awaiting upload",
        }, update_modified=False)
