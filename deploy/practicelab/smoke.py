"""Browser acceptance for a synthetic scheduler account on a Frappe site."""

import os
import re
import subprocess

from playwright.sync_api import expect, sync_playwright

from openhr_staffing_fixture import ATTENDANCE_EXCEPTION, DAY, OUTAGE, RECEIPT


BASE = os.environ["PRACTICELAB_URL"].rstrip("/")
EMAIL = os.environ["PRACTICELAB_SMOKE_USER"]
PASSWORD = os.environ["PRACTICELAB_SMOKE_PASSWORD"]
API = "/api/method/open_practice.frappe_session_desk.request"
BOOK_APPOINTMENT_LABEL = "Book appointment"
SELECTED_APPOINTMENT_SELECTOR = ".appointment[aria-pressed=true]"
PUBLISHED_ROSTER_COVERED_TEXT = "Published roster · Meets demand"
PROCEDURE_SUMMARY = "09:00–09:30 · Peak 2 procedure-qualified RNs · 20 RN-minutes"
ATTENDANCE_REVIEW = "1 attendance exception needs review"


def sign_in(page, user):
    page.locator("#login_email").fill(user)
    page.locator("#login_password").fill(PASSWORD)
    page.locator(".btn-login").click()


def check_desk_workspace(browser, appointment_reference):
    page = browser.new_page()
    try:
        page.goto(BASE + "/app")
        expect(page).to_have_url(re.compile("/login"))
        sign_in(page, "Administrator")
        expect(page).to_have_url(re.compile("/app(?:[/?#]|$)"), timeout=15_000)
        page.get_by_role("link", name="openPractice", exact=True).click(timeout=15_000)
        expect(page).to_have_url(BASE + "/app/openpractice")
        page.get_by_role("link", name="Session Desk", exact=True).click()
        expect(page).to_have_url(BASE + "/practice")
        expect(page.get_by_role("button", name="New appointment")).to_be_enabled()
        page.locator(f'.appointment[data-appointment="{appointment_reference}"]').click()
        page.get_by_role("button", name="Open test billing case", exact=True).click()
        case_route = BASE + "/app/openpractice-billing-case/"
        expect(page).to_have_url(re.compile(re.escape(case_route) + r"OPC-\d{9}$"))
        case_name = page.url.removeprefix(case_route)
        response = page.request.get(BASE + "/api/resource/OpenPractice%20Billing%20Case/" + case_name)
        assert response.ok
        case = response.json()["data"]
        assert case["source_appointment"] == appointment_reference
        assert case["chart_encounter_ref"].startswith("OC-MOCK-DESK-000001-")
        assert case["docstatus"] == 0 and not case["coverage_verified"]
        print("Passed the openPractice Workspace shortcut and linked draft billing case.")
    finally:
        page.close()


def check_staffing_demand(page):
    day = DAY
    view_day = page.get_by_label("Schedule date")
    view_day.fill(day)
    staffing = page.get_by_role("region", name="Staffing demand")
    expect(staffing).to_contain_text("No staffing requirements for this date.")
    booking_ids = []
    for patient in ("demo-02", "demo-03"):
        page.get_by_role("button", name="New appointment").click()
        booking = page.get_by_role("dialog", name="New appointment")
        booking.get_by_label("Patient", exact=True).select_option(patient)
        booking.get_by_label("Visit type", exact=True).select_option("procedure-rn-10")
        booking.get_by_label("Location", exact=True).select_option("clinic")
        booking.get_by_label("Time", exact=True).fill("09:10")
        booking.get_by_role("button", name=BOOK_APPOINTMENT_LABEL).click()
        expect(booking).to_be_hidden()
        booking_ids.append(page.locator(SELECTED_APPOINTMENT_SELECTOR).get_attribute("data-appointment"))
    expected = "09:10–09:20 · 2 procedure-qualified RNs · 20 RN-minutes"
    expect(staffing.get_by_text(expected, exact=True)).to_be_visible()
    page.reload()
    view_day.fill(day)
    expect(staffing.get_by_text(expected, exact=True)).to_be_visible()
    expect(staffing.get_by_text(PROCEDURE_SUMMARY, exact=True)).to_be_visible()
    read_staffing_coverage(page, booking_ids)
    print("Passed saved procedures with 2 qualified RNs from 09:10 to 09:20 and a 2-RN peak and 20 RN-minutes in the 09:00 to 09:30 bucket.")

    if os.environ.get("PRACTICELAB_SMOKE_STAFFING_OUTAGE") == "1":
        check_staffing_outage(page, staffing, view_day, expected, booking_ids)


def read_staffing_coverage(page, booking_ids):
    response = page.request.get(BASE + API, params={"route": f"/api/staffing/{DAY}"})
    assert response.ok
    assert ATTENDANCE_EXCEPTION not in response.text()
    [clinic] = response.json()["message"]
    [interval] = clinic["demand"]
    assert clinic["location"] == "clinic" and len(set(booking_ids)) == 2
    assert interval["booking_ids"] == sorted(booking_ids)
    assert interval["headcount"] == 2 and interval["staff_minutes"] == 20
    [bucket] = clinic["half_hour_demand"]
    assert (bucket["starts_at"][11:16], bucket["ends_at"][11:16]) == ("09:00", "09:30")
    assert (bucket["role"], bucket["qualification"], bucket["peak_headcount"], bucket["staff_minutes"]) == (
        "RN", "procedure-qualified", 2, 20,
    )
    return clinic["coverage"]


def check_staffing_outage(page, staffing, view_day, expected, booking_ids):
    expect(staffing.get_by_text(PUBLISHED_ROSTER_COVERED_TEXT, exact=True)).to_be_visible()
    expect(staffing.get_by_text(ATTENDANCE_REVIEW, exact=True)).to_be_visible()
    expect(staffing.get_by_text("09:10–09:12:30 · 1 procedure-qualified RN · 2.5 RN-minutes", exact=True)).to_be_visible()
    covered = read_staffing_coverage(page, booking_ids)
    assert covered["published"] == [] and covered["revised"] == []
    assert covered["unresolved_attendance_exceptions"] == 1
    [gap] = covered["approved"]
    assert (gap["starts_at"], gap["ends_at"], gap["staff_minutes"]) == (
        f"{DAY}T09:10-07:00", f"{DAY}T09:12:30-07:00", 2.5,
    )
    assert gap["booking_ids"] == sorted(booking_ids)

    subprocess.run(["docker", "exec", "practice", "rm", "-f", RECEIPT], check=True)
    subprocess.run(["docker", "exec", "practice", "touch", OUTAGE], check=True)
    try:
        page.reload()
        view_day.fill(DAY)
        expect(staffing.get_by_text(expected, exact=True)).to_be_visible()
        expect(staffing.get_by_text(PROCEDURE_SUMMARY, exact=True)).to_be_visible()
        expect(staffing.get_by_text("Roster coverage unavailable", exact=True)).to_be_visible()
        expect(staffing.get_by_text(PUBLISHED_ROSTER_COVERED_TEXT, exact=True)).to_have_count(0)
        expect(staffing.get_by_text(ATTENDANCE_REVIEW, exact=True)).to_have_count(0)
        assert read_staffing_coverage(page, booking_ids) is None
        subprocess.run(["docker", "exec", "practice", "test", "-f", RECEIPT], check=True)

        page.get_by_role("button", name="New appointment").click()
        booking = page.get_by_role("dialog", name="New appointment")
        booking.get_by_label("Patient", exact=True).select_option("demo-01")
        booking.get_by_label("Visit type", exact=True).select_option("standard")
        booking.get_by_label("Location", exact=True).select_option("clinic")
        booking.get_by_label("Time", exact=True).fill("09:25")
        booking.get_by_role("button", name=BOOK_APPOINTMENT_LABEL).click()
        expect(booking).to_be_hidden()
        expect(page.locator("#notice")).to_have_text("Appointment booked.")
        reference = page.locator(SELECTED_APPOINTMENT_SELECTOR).get_attribute("data-appointment")
        response = page.request.get(BASE + API, params={"route": "/api/appointments"})
        assert response.ok
        saved = next(row for row in response.json()["message"] if row["id"] == reference)
        assert saved["day"] == DAY and saved["time"] == "09:25" and saved["visit_type"] == "standard"
        assert read_staffing_coverage(page, booking_ids) is None
    finally:
        subprocess.run(["docker", "exec", "practice", "rm", "-f", OUTAGE], check=True)

    page.reload()
    view_day.fill(DAY)
    expect(staffing.get_by_text(expected, exact=True)).to_be_visible()
    expect(staffing.get_by_text(PROCEDURE_SUMMARY, exact=True)).to_be_visible()
    expect(staffing.get_by_text(PUBLISHED_ROSTER_COVERED_TEXT, exact=True)).to_be_visible()
    expect(staffing.get_by_text(ATTENDANCE_REVIEW, exact=True)).to_be_visible()
    assert read_staffing_coverage(page, booking_ids) == covered
    print("Passed saved-booking demand, appointment booking and roster readback through an openHR HTTP 503 and recovery.")
    print("Passed separate display of the approved 2 RN-minute shortfall and 1 unresolved attendance exception.")


def check_staffing_clock_change(page):
    page.get_by_label("Schedule date").fill("2027-11-07")
    staffing = page.get_by_role("region", name="Staffing demand")
    for slot, summary in (
        ("01:10", "01:10 UTC-06:00–01:20 UTC-06:00 · 1 procedure-qualified RN · 10 RN-minutes"),
        ("01:55", "01:55 UTC-06:00–01:05 UTC-07:00 · 1 procedure-qualified RN · 10 RN-minutes"),
    ):
        page.get_by_role("button", name="New appointment").click()
        booking = page.get_by_role("dialog", name="New appointment")
        booking.get_by_label("Patient", exact=True).select_option("demo-02")
        booking.get_by_label("Visit type", exact=True).select_option("procedure-rn-10")
        booking.get_by_label("Location", exact=True).select_option("clinic")
        booking.get_by_label("Time", exact=True).fill(slot)
        booking.get_by_role("button", name=BOOK_APPOINTMENT_LABEL).click()
        expect(booking).to_be_hidden()
        expect(staffing.get_by_text(summary, exact=True)).to_be_visible()

    for summary in (
        "01:30 UTC-06:00–01:00 UTC-07:00 · Peak 1 procedure-qualified RN · 5 RN-minutes",
        "01:00 UTC-07:00–01:30 UTC-07:00 · Peak 1 procedure-qualified RN · 5 RN-minutes",
    ):
        expect(staffing.get_by_text(summary, exact=True)).to_be_visible()
    print("Passed staffing display through the fall clock change, including both UTC offsets.")


def check_scheduler_wrap(page, check_desk):
    # The Desk rehearsal requires a biller to check the chart after wrap-up.
    heading = "Wrapped up" if check_desk else "Ready for billing"
    expect(page.get_by_role("heading", name=heading, exact=True)).to_be_visible()
    if check_desk:
        expect(page.get_by_text("Billing readiness requires a biller to check the chart.", exact=True)).to_be_visible()
        expect(page.get_by_role("button", name="Open test billing case")).to_have_count(0)


def main():
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page()
        page.goto(BASE + "/practice")
        expect(page).to_have_url(re.compile("/login"))
        denied = page.request.get(BASE + API, params={"route": "/api/patients"})
        if denied.status not in (401, 403):
            raise AssertionError(f"Anonymous API access should be denied, got HTTP {denied.status}")
        sign_in(page, EMAIL)
        expect(page).to_have_url(re.compile("/practice$"), timeout=15_000)

        page.get_by_role("button", name="New appointment").click()
        page.locator('#booking-form [name="patient"]').select_option("demo-01")
        page.locator('#booking-form [name="location"]').select_option("clinic")
        page.get_by_role("button", name=BOOK_APPOINTMENT_LABEL).click()
        expect(page.locator("#notice")).to_have_text("Appointment booked.")
        appointment = page.locator(SELECTED_APPOINTMENT_SELECTOR)
        reference = appointment.get_attribute("data-appointment")

        for action in ("Register arrival", "Mark patient ready", "Start session", "End session"):
            page.get_by_role("button", name=action, exact=True).click()
        wrap = page.get_by_role("button", name="Wrap up session", exact=True)
        expect(wrap).to_be_disabled()
        page.locator("#chart-complete").check()
        wrap.click()
        check_desk = os.environ.get("PRACTICELAB_SMOKE_CHECK_DESK") == "1"
        check_scheduler_wrap(page, check_desk)

        page.reload()
        check_scheduler_wrap(page, check_desk)
        result = page.request.get(BASE + API, params={"route": "/api/appointments"})
        if not result.ok:
            raise AssertionError(f"Appointment readback failed, got HTTP {result.status}")
        stored = next(app for app in result.json()["message"] if app["id"] == reference)
        if check_desk:
            assert stored["billing_check_required"] is True and stored["ready_for_billing"] is False
            assert not stored.get("mock_billing_available")
        else:
            assert stored["ready_for_billing"] is True
        assert [event["stage"] for event in stored["events"]] == [
            "scheduled", "available", "ready", "started", "ended", "wrapped",
        ]
        assert all(event["recorded_by"] == EMAIL for event in stored["events"])
        print("Passed Frappe sign-in, appointment booking, all six stages, and database readback.")
        if check_desk:
            check_desk_workspace(browser, reference)
        check_staffing_demand(page)
        check_staffing_clock_change(page)
        browser.close()


if __name__ == "__main__":
    main()
