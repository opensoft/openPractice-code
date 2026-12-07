"""Persist completed synthetic Staffing QA results in the PracticeLab site database."""

import json

import frappe


DOCTYPE = "OpenPractice Staffing QA Result"
EVENT_FIELDS = (
    "stage", "simultaneous_rns", "rn_minutes", "start", "end", "fixture_date",
    "planned_shortfall_rn_minutes",
)
OUTCOME_FIELDS = (
    "stage", "fixture_date", "arrival", "actual_gap_start", "actual_gap_end", "actual_rn_minutes_short",
)
BOOKING_FIELDS = ("name", "day", "slot", "location", "visit_type")


def save_completed(provider, result):
    """Save the public result once under its original run ID."""
    if result["status"] not in ("Passed", "Failed"):
        raise ValueError("Only completed Staffing QA runs can be saved.")
    snapshot = {field: result[field] for field in ("id", "company", "status", "updated")}
    snapshot["bookings"] = [
        {field: booking[field] for field in BOOKING_FIELDS} for booking in result["bookings"]
    ]
    snapshot["events"] = [
        {field: event[field] for field in EVENT_FIELDS if field in event} for event in result["events"]
    ]
    if result["status"] == "Passed":
        outcome = result["outcome"]
        snapshot["outcome"] = {field: outcome[field] for field in OUTCOME_FIELDS if field in outcome}
    else:
        snapshot["detail"] = result["detail"]
    frappe.get_doc({
        "doctype": DOCTYPE,
        "operator": frappe.session.user,
        "company": result["company"],
        "provider": provider,
        "result_json": json.dumps(snapshot),
    }).insert(ignore_permissions=True, ignore_if_duplicate=True, set_name=result["id"])


def latest_completed(provider, company):
    snapshot = frappe.db.get_value(
        DOCTYPE,
        {"operator": frappe.session.user, "company": company, "provider": provider},
        "result_json",
        order_by="creation desc, name desc",
    )
    return json.loads(snapshot) if snapshot else None
