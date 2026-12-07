"""Persist completed synthetic Staffing QA results in the PracticeLab site database."""

import json

import frappe


DOCTYPE = "OpenPractice Staffing QA Result"
FAILED_DETAIL = "The Staffing QA run could not complete. Start it again."
TIMED_OUT_DETAIL = "The QA run timed out. Start it again."
PUBLIC_FAILURE_DETAILS = (
    TIMED_OUT_DETAIL,
    "The PracticeLab worker could not queue this run.",
    "This live provider already has a QA run in progress. Try again shortly.",
    "Microsoft QA sign-in could not start.",
    "Microsoft QA sign-in was interrupted.",
    "Microsoft sign-in expired. Start T-13 again.",
    "Microsoft sign-in was declined or expired. Start T-13 again.",
    "Microsoft could not complete QA sign-in.",
    "Sign in with the displayed synthetic Teams QA account.",
    "The synthetic Company connection changed before the run.",
    "The saved bookings changed. Select the bookings again.",
    "No unused Teams QA window was available in the last 30 days.",
    "Live T-13 needs both original RNs scheduled and the designated float available.",
    "The configured QA schedule or synthetic RN group is unavailable.",
)
EVENT_FIELDS = (
    "stage", "simultaneous_rns", "rn_minutes", "start", "end", "fixture_date",
    "planned_shortfall_rn_minutes",
)
OUTCOME_FIELDS = (
    "stage", "fixture_date", "arrival", "actual_gap_start", "actual_gap_end", "actual_rn_minutes_short",
)
BOOKING_FIELDS = ("name", "day", "slot", "location", "visit_type")


def public_failure_detail(detail):
    return detail if detail in PUBLIC_FAILURE_DETAILS else FAILED_DETAIL


def completed_snapshot(result):
    """Project a terminal result without transient provider and sign-in fields."""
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
        snapshot["detail"] = public_failure_detail(result.get("detail"))
    return snapshot


def save_completed(provider, result):
    """Save the public result once under its original run ID."""
    snapshot = completed_snapshot(result)
    frappe.get_doc({
        "doctype": DOCTYPE,
        "operator": frappe.session.user,
        "company": result["company"],
        "provider": provider,
        "result_json": json.dumps(snapshot),
    }).insert(ignore_permissions=True, ignore_if_duplicate=True, set_name=result["id"])


def latest_completed(provider, company):
    rows = frappe.db.sql(
        """SELECT result_json
           FROM `tabOpenPractice Staffing QA Result`
           WHERE `operator` = %s AND company = %s AND provider = %s
           ORDER BY CAST(JSON_UNQUOTE(JSON_EXTRACT(result_json, '$.updated')) AS DECIMAL(22, 9)) DESC,
                    creation DESC, name DESC
           LIMIT 1""",
        (frappe.session.user, company, provider),
    )
    if not rows:
        return None
    snapshot = json.loads(rows[0][0])
    if snapshot["status"] == "Failed":
        snapshot["detail"] = public_failure_detail(snapshot.get("detail"))
    return snapshot
