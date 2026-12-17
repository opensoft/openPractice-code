"""Provision the synthetic acceptance account on a disposable Frappe site."""

import os
import re

import frappe

from open_practice.frappe_session_desk import ROLE, enabled


def create_user():
    if not enabled() or frappe.session.user != "Administrator":
        frappe.throw("Create the rehearsal user on a configured PracticeLab site.", frappe.PermissionError)
    email = os.environ["PRACTICELAB_SMOKE_USER"]
    password = os.environ["PRACTICELAB_SMOKE_PASSWORD"]
    if not re.fullmatch(r"scheduler(?:-[a-z0-9]+)?@example\.org", email):
        raise ValueError("Use a synthetic scheduler address at example.org.")
    frappe.get_doc({
        "doctype": "User", "email": email, "first_name": "Synthetic", "last_name": "Scheduler Demo",
        "user_type": "Website User", "send_welcome_email": 0, "new_password": password,
        "roles": [{"role": ROLE}],
    }).insert()
    frappe.db.commit()


def verify_staffing_receipts():
    from open_practice.qa_staffing_results import DOCTYPE, FAILED_DETAIL, latest_completed, save_completed

    if frappe.local.site != "practicelab.localhost" or frappe.session.user != "Administrator":
        raise frappe.PermissionError
    company = "Synthetic Staffing Receipt QA"
    first = {
        "id": "f" * 32, "company": company, "status": "Failed", "updated": 1700000000.000001,
        "bookings": [], "events": [], "detail": "Graph request: fixture-provider-id",
    }
    latest = dict(first, id="0" * 32, status="Passed", updated=1700000000.000002, outcome={"stage": "PASS"})
    for result in (latest, first):
        save_completed("T-13", result)
        frappe.db.set_value(DOCTYPE, result["id"], "creation", "2026-12-04 09:20:00", update_modified=False)
    assert latest_completed("T-13", company)["id"] == latest["id"]
    assert latest_completed("T-26", company) is None
    assert latest_completed("T-13", "Synthetic Other Practice") is None
    assert "fixture-provider-id" not in frappe.db.get_value(DOCTYPE, first["id"], "result_json")
    frappe.delete_doc(DOCTYPE, latest["id"], ignore_permissions=True)
    assert latest_completed("T-13", company)["detail"] == FAILED_DETAIL
    frappe.db.rollback()
    print("Staffing QA database preserved completion order, scope, and public failure details.")
