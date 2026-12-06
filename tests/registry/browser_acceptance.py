"""Exercise the registry UI against the disposable pinned Frappe bench."""

import os
import re
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright

from bench_acceptance import OFFICE_REGISTRAR, REGISTRAR, SETUP_ONLY


BASE = os.environ["REGISTRY_BROWSER_ORIGIN"]
SITE = os.environ["REGISTRY_BROWSER_SITE"]
PREFIX = "/api/method/open_practice.registry.api.v1."
STAGES = (
    ("Mark available", "available"),
    ("Mark patient ready", "ready"),
    ("Start session", "started"),
    ("End session", "ended"),
)


def open_staff(browser, user, *, from_home=False):
    context = browser.new_context(
        base_url=BASE, extra_http_headers={"X-Frappe-Site-Name": SITE},
        viewport={"width": 1440, "height": 1500},
    )
    login = context.request.post("/api/method/login", form={
        "usr": user, "pwd": os.environ["REGISTRY_TEST_PASSWORD"],
    })
    assert login.ok, "Could not establish the named synthetic Frappe session"
    page = context.new_page()
    page.set_default_timeout(20_000)
    if from_home:
        page.goto("/")
        with page.expect_response(lambda response: urlsplit(response.url).path == "/registry-staff") as pending:
            page.get_by_role("link", name="Patient Registry").click()
        response = pending.value
    else:
        response = page.goto("/registry-staff")
    assert response.ok and "no-store" in response.headers.get("cache-control", "")
    expect(page).to_have_url(re.compile("/registry-staff$"))
    return context, page


def button(page, label):
    return page.get_by_role("button", name=label, exact=True)


def field(page, label, value):
    target = page.get_by_role("textbox", name=label, exact=True)
    target.click()
    # Flutter attaches the editor to a form after the semantics control receives focus.
    expect(target).to_have_attribute("form", re.compile(".+"))
    target.fill(value)
    expect(target).to_have_value(value)


def click_method(page, label, method):
    with page.expect_response(lambda response: urlsplit(response.url).path == PREFIX + method) as pending:
        button(page, label).click()
    response = pending.value
    assert response.ok, f"{method} returned HTTP {response.status}"
    assert "no-store" in response.headers.get("cache-control", "")
    return response.json()["message"]["result"]


def search(page):
    field(page, "Legal first name", "Synthetic Browser")
    field(page, "Legal last name", "Registry")
    field(page, "Birth date (YYYY-MM-DD)", "1990-12-12")
    return click_method(page, "Search patients", "search_candidates")


def assert_no_browser_storage(page):
    stored = page.evaluate("""async () => ({
        keys: [...Object.keys(localStorage), ...Object.keys(sessionStorage)],
        workers: navigator.serviceWorker ? (await navigator.serviceWorker.getRegistrations()).length : 0,
    })""")
    assert not stored["keys"], "Staff registry unexpectedly wrote browser storage"
    assert stored["workers"] == 0, "Staff registry unexpectedly registered a service worker"


def verify_record_editing(page, patient_id):
    initial = click_method(page, "Open patient record", "read_patient")
    assert initial["patient_id"] == patient_id
    assert set(initial["staff_actions"]) == {"update", "contact_update"}
    button(page, "Edit demographics").click()
    field(page, "Preferred name", "Synthetic Preferred")
    updated = click_method(page, "Save demographics", "update_patient")
    assert updated["preferred_name"] == "Synthetic Preferred"
    assert updated["revision"] != initial["revision"]

    button(page, "Add email").click()
    field(page, "Email address", "old@registry.test")
    field(page, "Effective from (YYYY-MM-DD)", "2025-01-01")
    created = click_method(page, "Save contact", "change_patient_fact")["fact"]
    expect(page.get_by_text("old@registry.test", exact=True)).to_be_visible()

    button(page, "Revise email").click()
    field(page, "Email address", "new@registry.test")
    field(page, "Effective from (YYYY-MM-DD)", "2025-03-01")
    revised = click_method(page, "Save contact", "change_patient_fact")["fact"]
    assert revised["fact_id"] == created["fact_id"]
    assert revised["version_id"] != created["version_id"]
    expect(page.get_by_text("new@registry.test", exact=True)).to_be_visible()

    field(page, "As-of date (YYYY-MM-DD)", "2025-02-01")
    historic = click_method(page, "View date", "read_patient")
    assert historic["facts_as_of"] == "2025-02-01"
    earlier, = historic["contacts"]["emails"]
    assert earlier["version_id"] == created["version_id"]
    assert earlier["effective_through"] == "2025-02-28"
    expect(page.get_by_text("old@registry.test", exact=True)).to_be_visible()
    expect(page.get_by_text("new@registry.test", exact=True)).to_have_count(0)
    expect(button(page, "Revise email")).to_have_count(0)

    histories = click_method(page, "Show version history", "read_patient")
    assert {row["version_id"] for row in histories["contacts"]["history"]} == {
        created["version_id"], revised["version_id"],
    }
    expect(page.get_by_role("heading", name="Contact version history")).to_be_visible()


def main():
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        context, page = open_staff(browser, REGISTRAR, from_home=True)
        registry_requests = []
        page.on("request", lambda request: registry_requests.append(request) if PREFIX in request.url else None)
        expect(page.get_by_role("heading", name="Find a patient")).to_be_visible(timeout=30_000)
        assert search(page)["items"] == []
        expect(page.get_by_text("No exact match.")).to_be_visible()
        patient = click_method(page, "Register patient", "register_patient")
        expect(page.get_by_role("heading", name="Selected patient")).to_be_visible()
        page.get_by_role("button", name=re.compile("Location")).click()
        page.get_by_role("menuitem", name="Synthetic Registry ALF", exact=True).click()
        page.get_by_role("button", name=re.compile("Visit mode")).click()
        page.get_by_role("menuitem", name="Telemedicine", exact=True).click()
        appointment = click_method(page, "Book session", "book_session")
        assert appointment["patient_id"] == patient["patient_id"]
        assert appointment["location_kind"] == "alf" and appointment["mode"] == "telemedicine"
        for label, stage in STAGES:
            result = click_method(page, label, "advance_session")
            assert result["appointment_id"] == appointment["appointment_id"] and result["stage"] == stage
        button(page, "Wrap up session").click()
        expect(page.get_by_text("Confirm chart completion", exact=True)).to_be_visible()
        result = click_method(page, "Confirm and wrap up", "advance_session")
        assert result["appointment_id"] == appointment["appointment_id"] and result["ready_for_billing"]
        expect(page.get_by_text(re.compile("^Ready for billing"))).to_be_visible()
        assert_no_browser_storage(page)

        page.reload()
        matches = search(page)
        assert [row["patient_id"] for row in matches["items"]] == [patient["patient_id"]]
        sessions = click_method(
            page, "Synthetic Browser Registry Select patient", "list_sessions"
        )["sessions"]
        assert [
            row["appointment_id"] for row in sessions if row["ready_for_billing"]
            and row["patient_id"] == patient["patient_id"]
        ] == [appointment["appointment_id"]]
        expect(page.get_by_text(re.compile("^Ready for billing"))).to_be_visible()
        verify_record_editing(page, patient["patient_id"])
        assert_no_browser_storage(page)
        assert all(request.method == "POST" and not urlsplit(request.url).query for request in registry_requests)
        context.close()

        context, page = open_staff(browser, OFFICE_REGISTRAR, from_home=True)
        matches = search(page)
        assert [row["patient_id"] for row in matches["items"]] == [patient["patient_id"]]
        button(page, "Synthetic Browser Registry Select patient").click()
        read_only = click_method(page, "Open patient record", "read_patient")
        assert read_only["staff_actions"] == []
        expect(page.get_by_text("new@registry.test", exact=True)).to_be_visible()
        expect(button(page, "Edit demographics")).to_have_count(0)
        expect(button(page, "Revise email")).to_have_count(0)
        context.close()

        context, page = open_staff(browser, SETUP_ONLY)
        expect(page.get_by_text("No patient registry access is assigned to this account.")).to_be_visible(timeout=30_000)
        expect(button(page, "Search patients")).to_have_count(0)
        assert_no_browser_storage(page)
        context.close()
        print("Registry staff browser passed registration, ALF telemedicine booking, wrap-up, reload, patient edits, dated history, and staff access boundaries.")


if __name__ == "__main__":
    main()
