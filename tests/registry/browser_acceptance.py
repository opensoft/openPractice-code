"""Exercise the registry UI against the disposable pinned Frappe bench."""

from datetime import date, timedelta
from hashlib import sha256
import json
import os
from pathlib import Path
import re
from urllib.parse import quote, urlsplit

from playwright.sync_api import Error as PlaywrightError, expect, sync_playwright
from claimlab.x837p import parse
from open_practice.tests.test_novitas_ack import response_277, response_999

from bench_acceptance import (
    AUTHORITY_GUARANTOR_REVIEWER, AUTHORITY_OFFICE, AUTHORITY_PATIENT, AUTHORITY_STAFF,
    BOOKED_DUPLICATE, BOOKED_STAYING, BROWSER_DUPLICATE_NAME, BROWSER_DUPLICATE_RECORD,
    BROWSER_LIFECYCLE_PREFIX, BROWSER_PATIENT_BIRTH_DATE, BROWSER_PATIENT_CONFLICT_MEMBER_ID, BROWSER_PATIENT_EMAIL, BROWSER_PATIENT_FAMILY,
    BROWSER_PATIENT_GIVEN, BROWSER_PATIENT_MEMBER_ID, BROWSER_PATIENT_NAME, BROWSER_PATIENT_ORIGINAL_MEMBER_ID,
    BROWSER_PATIENT_PREFERRED, BROWSER_PATIENT_REVISED_EMAIL,
    BROWSER_PATIENT_SCHEDULED_MEMBER_ID, BROWSER_PATIENT_FUTURE_MEMBER_ID,
    BROWSER_REVIEW_NAME, BROWSER_REVIEW_PATIENT, BROWSER_STAYING_NAME, BROWSER_STAYING_RECORD,
    FUTURE_SCOPE_ENTITY, GUARANTOR_READER, LINKED_NAME, OFFICE_REGISTRAR,
    OTHER_REGISTRAR, OWNER_BROWSER_PARTY, OWNER_SOLE_PARTY, PRACTICE_B, REGISTRAR, SCOPE_ENTITY, SCOPE_OFFICE, SETUP_ONLY,
    SYNTHETIC_DOB, SYSTEM_MANAGER, DiagnosticBrowser, HttpSession, api_error, api_ok, fact_request,
    require_browser_patient_ids, require_tls_origin, run_audit_fixture,
)


BASE = os.environ["REGISTRY_BROWSER_ORIGIN"]
require_tls_origin(BASE)
SITE = os.environ["REGISTRY_BROWSER_SITE"]
PREFIX = "/api/method/open_practice.registry.api.v1."
STAGES = (
    ("Mark available", "available"),
    ("Mark patient ready", "ready"),
    ("Start session", "started"),
    ("End session", "ended"),
)


def staff_context(browser, user):
    context = browser.new_context(
        base_url=BASE, extra_http_headers={"X-Frappe-Site-Name": SITE},
        viewport={"width": 1440, "height": 1500},
    )
    login = context.request.post("/api/method/login", form={
        "usr": user, "pwd": os.environ["REGISTRY_TEST_PASSWORD"],
    })
    assert login.ok, "Could not establish the named synthetic Frappe session"
    session, = [cookie for cookie in context.cookies(BASE) if cookie["name"] == "sid"]
    assert session["secure"] and session["httpOnly"], "Unsafe browser registry session cookie."
    return context


def open_staff(browser, user, *, from_home=False, office=SCOPE_OFFICE, practice=SCOPE_ENTITY):
    context = staff_context(browser, user)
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
    if user != SETUP_ONLY:
        select_office(page, office, practice=practice)
    return context, page


def select_office(page, office=SCOPE_OFFICE, *, practice=SCOPE_ENTITY):
    page.get_by_role("button", name=re.compile("^Practice and office")).click()
    primary = re.compile(rf"^{re.escape(practice)}.*{re.escape(office)}$")
    page.get_by_role("menuitem", name=primary).click()


def button(page, label):
    return page.get_by_role("button", name=label, exact=True)


def field(page, label, value):
    target = page.get_by_role("textbox", name=label, exact=True)
    target.click()
    expect(target).to_be_focused()
    expect(target).to_have_attribute("autocomplete", "off")
    # Flutter can replace the focused input while attaching the keyboard.
    target.evaluate("() => new Promise(done => requestAnimationFrame(() => requestAnimationFrame(done)))")
    expect(target).to_be_focused()
    expect(target).to_have_attribute("autocomplete", "off")
    target.press("ControlOrMeta+a")
    if value:
        target.press_sequentially(value, delay=15)
    else:
        target.press("Backspace")
    expect(target).to_have_value(value)


def click_method(page, label, method, *, conflict=None, within=None):
    target = button(within or page, label)
    # A save can refresh the same record before the next button is enabled.
    target.click(trial=True)
    endpoint = BASE.rstrip("/") + PREFIX + method
    requests = []
    routed = None
    captured = None
    failed = False

    def matches(request):
        return request.method == "POST" and request.url == endpoint

    def observe(request):
        if matches(request):
            requests.append(request)

    # Capture only the real read before Chromium discards its no-store body.
    def forward(route):
        nonlocal routed, captured, failed
        routed = route.request
        reply = None
        try:
            if not matches(routed):
                raise PlaywrightError("Unexpected registry read request")
            # The page waits 20 seconds. Finish or abort the intercepted read first.
            reply = route.fetch(timeout=15_000, max_redirects=0, max_retries=0)
            if reply.url != endpoint or 300 <= reply.status < 400:
                raise PlaywrightError("Unexpected registry read redirect")
            captured = (reply.status, reply.body())
            route.fulfill(response=reply)
        except PlaywrightError:
            # The exception's call log can contain the session cookie and CSRF token.
            failed = True
            if not page.is_closed():
                try:
                    route.abort()
                except PlaywrightError:
                    pass  # Chromium may already have closed the route.
        finally:
            if reply is not None:
                reply.dispose()

    # A patient switch can discard a completed session list before response.json().
    # Only forward reads. A booking or billing command must never be replayed here.
    capture = method in {"read_review", "read_patient", "list_sessions"}
    if capture:
        page.route(endpoint, forward, times=1)
    page.on("request", observe)
    try:
        with page.expect_request_finished(matches) as pending:
            if capture:
                # Aborts emit requestfailed instead of requestfinished. A failed read
                # has no response, so leave the completion wait immediately.
                with page.expect_request(matches) as sent:
                    target.click()
                assert sent.value.response() is not None, "Registry read forwarding failed"
            else:
                target.click()
        request = pending.value
        assert requests == [request], "Expected exactly one registry POST for this click"
        if method == "book_session":
            assert request.headers.get("idempotency-key"), "Booking needs a retry key"
        response = request.existing_response
        assert response is not None and response.url == endpoint
        assert "no-store" in {part.strip().lower() for part in response.headers.get("cache-control", "").split(",")}
        if capture:
            assert routed == request and captured is not None
            status, body = captured
            assert status == response.status
            message = json.loads(body)["message"]
        else:
            message = response.json()["message"]
    finally:
        page.remove_listener("request", observe)
        # A one-shot route removes itself on entry. Unroute only an unused one.
        if capture and routed is None:
            page.unroute(endpoint, forward)
        if failed:
            raise AssertionError("Registry read forwarding failed") from None
    if conflict is not None:
        assert response.status == 409 and message["code"] == conflict
        return message
    assert response.ok, f"{method} returned HTTP {response.status}"
    return message["result"]


def search(page):
    field(page, "Legal first name", BROWSER_PATIENT_GIVEN)
    field(page, "Legal last name", BROWSER_PATIENT_FAMILY)
    field(page, "Birth date (YYYY-MM-DD)", BROWSER_PATIENT_BIRTH_DATE)
    return click_method(page, "Search patients", "search_candidates")


def assert_no_browser_storage(page):
    stored = page.evaluate("""async () => ({
        autofill: document.querySelectorAll('flt-text-editing-host form [autocomplete="on"]').length,
        keys: [...Object.keys(localStorage), ...Object.keys(sessionStorage)],
        workers: navigator.serviceWorker ? (await navigator.serviceWorker.getRegistrations()).length : 0,
    })""")
    assert not stored["autofill"], "Staff registry retained an autofill input"
    assert not stored["keys"], "Staff registry unexpectedly wrote browser storage"
    assert stored["workers"] == 0, "Staff registry unexpectedly registered a service worker"


def verify_record_editing(page, patient_id):
    initial = click_method(page, "Open patient record", "read_patient")
    assert initial["patient_id"] == patient_id
    assert set(initial["staff_actions"]).issuperset({
        "update", "contact_update", "coverage_update", "guarantor_update", "contact_holds",
    })
    button(page, "Edit demographics").click()
    field(page, "Preferred name", BROWSER_PATIENT_PREFERRED)
    updated = click_method(page, "Save demographics", "update_patient")
    assert updated["preferred_name"] == BROWSER_PATIENT_PREFERRED
    assert updated["revision"] != initial["revision"]

    button(page, "Add email").click()
    field(page, "Email address", BROWSER_PATIENT_EMAIL)
    field(page, "Effective from (YYYY-MM-DD)", "2025-01-01")
    created = click_method(page, "Save contact", "change_patient_fact")["fact"]
    expect(page.get_by_text(BROWSER_PATIENT_EMAIL, exact=True)).to_be_visible()

    button(page, "Revise email").click()
    field(page, "Email address", BROWSER_PATIENT_REVISED_EMAIL)
    field(page, "Effective from (YYYY-MM-DD)", "2025-03-01")
    revised = click_method(page, "Save contact", "change_patient_fact")["fact"]
    assert revised["fact_id"] == created["fact_id"]
    assert revised["version_id"] != created["version_id"]
    expect(page.get_by_text(BROWSER_PATIENT_REVISED_EMAIL, exact=True)).to_be_visible()

    field(page, "As-of date (YYYY-MM-DD)", "2025-02-01")
    historic = click_method(page, "View date", "read_patient")
    assert historic["facts_as_of"] == "2025-02-01"
    earlier, = historic["contacts"]["emails"]
    assert earlier["version_id"] == created["version_id"]
    assert earlier["effective_through"] == "2025-02-28"
    expect(page.get_by_text(BROWSER_PATIENT_EMAIL, exact=True)).to_be_visible()
    expect(page.get_by_text(BROWSER_PATIENT_REVISED_EMAIL, exact=True)).to_have_count(0)
    expect(button(page, "Revise email")).to_have_count(0)

    histories = click_method(page, "Show version history", "read_patient")
    assert {row["version_id"] for row in histories["contacts"]["history"]} == {
        created["version_id"], revised["version_id"],
    }
    expect(page.get_by_role("heading", name="Contact version history")).to_be_visible()


def verify_coverage_editing(page, patient_id):
    current = click_method(page, "View current record", "read_patient")
    assert current["patient_id"] == patient_id
    assert "Synthetic Denver Payer" in {row["name"] for row in current["coverage_payers"]}
    assert "Synthetic Payer" not in {row["name"] for row in current["coverage_payers"]}
    click_method(page, "Hide version history", "read_patient")

    def add_coverage(member_id, start):
        button(page, "Add coverage").click()
        page.get_by_role("button", name=re.compile("^Payer organization")).click()
        page.get_by_role("menuitem", name="Synthetic Denver Payer", exact=True).click()
        field(page, "Member ID", member_id)
        field(page, "Effective from (YYYY-MM-DD)", start)

    add_coverage(BROWSER_PATIENT_ORIGINAL_MEMBER_ID, "2025-01-01")
    saved = click_method(page, "Save coverage", "change_patient_fact")
    created = saved["fact"]
    assert saved["patient_id"] == patient_id
    expect(page.get_by_text(f"Member ID: {BROWSER_PATIENT_ORIGINAL_MEMBER_ID}", exact=True)).to_be_visible()

    button(page, "Revise coverage").click()
    field(page, "Member ID", BROWSER_PATIENT_MEMBER_ID)
    field(page, "Effective from (YYYY-MM-DD)", "2025-03-01")
    changed = click_method(page, "Save coverage", "change_patient_fact")
    revised = changed["fact"]
    assert revised["fact_id"] == created["fact_id"] and revised["version_id"] != created["version_id"]
    expect(page.get_by_text(f"Member ID: {BROWSER_PATIENT_MEMBER_ID}", exact=True)).to_be_visible()

    add_coverage(BROWSER_PATIENT_CONFLICT_MEMBER_ID, "2025-02-01")
    refused = click_method(page, "Save coverage", "change_patient_fact", conflict="coverage_overlap")
    assert refused["conflict_fact_id"] == created["fact_id"]
    error = page.locator("flt-semantics").get_by_text(
        "Coverage with this priority already overlaps these dates.", exact=True
    )
    expect(error).to_be_visible()
    expect(page.get_by_role("textbox", name="Member ID", exact=True)).to_have_value(BROWSER_PATIENT_CONFLICT_MEMBER_ID)
    lookup = click_method(page, "Show conflicting coverage", "read_patient")
    assert lookup["revision"] == changed["revision"]
    assert lookup["patient_id"] == patient_id
    summary = page.locator("flt-semantics").get_by_text(
        "Conflicting primary coverage · Synthetic Denver Payer · 2025-01-01 through 2025-02-28",
        exact=True,
    )
    expect(summary).to_be_visible()
    expect(page.get_by_role("textbox", name="Member ID", exact=True)).to_have_value(BROWSER_PATIENT_CONFLICT_MEMBER_ID)
    button(page, "Cancel edit").click()
    expect(summary).to_have_count(0)
    field(page, "As-of date (YYYY-MM-DD)", "2025-02-01")
    historical = click_method(page, "View date", "read_patient")
    assert historical["revision"] == changed["revision"]
    assert "coverage_payers" not in historical
    original, = historical["coverages"]
    assert original["version_id"] == created["version_id"]
    assert original["effective_through"] == "2025-02-28"
    expect(page.get_by_text(f"Member ID: {BROWSER_PATIENT_ORIGINAL_MEMBER_ID}", exact=True)).to_be_visible()
    expect(page.get_by_text(f"Member ID: {BROWSER_PATIENT_MEMBER_ID}", exact=True)).to_have_count(0)
    expect(button(page, "Revise coverage")).to_have_count(0)
    history = click_method(page, "Show version history", "read_patient")
    assert {row["version_id"] for row in history["coverage_history"]} == {
        created["version_id"], revised["version_id"],
    }

    click_method(page, "View current record", "read_patient")
    button(page, "End coverage").click()
    field(page, "Effective from (YYYY-MM-DD)", "2025-04-01")
    ended = click_method(page, "Save coverage", "change_patient_fact")["fact"]
    assert ended["fact_id"] == created["fact_id"] and ended["active"] is False
    expect(page.get_by_text("No coverage on this date.")).to_be_visible()
    button(page, "Reactivate coverage").click()
    field(page, "Effective from (YYYY-MM-DD)", "2025-05-01")
    restored = click_method(page, "Save coverage", "change_patient_fact")["fact"]
    assert restored["fact_id"] == created["fact_id"] and restored["active"] is True
    assert restored["values"]["member_id"] == BROWSER_PATIENT_MEMBER_ID
    print("Registry staff browser passed conflict identification, draft preservation and dated coverage edits.")


def verify_guarantor_assignment(page, patient_id):
    expect(button(page, "End coverage")).to_be_enabled()
    current = click_method(page, "Hide version history", "read_patient")
    assert current["patient_id"] == patient_id and "coverage_history" not in current
    coverage, = current["coverages"]
    assert coverage["values"]["member_id"] == BROWSER_PATIENT_MEMBER_ID

    def choose(label, option):
        page.get_by_role("button", name=re.compile("^" + label)).click()
        page.get_by_role("menuitem", name=option, exact=True).click()

    button(page, "Change guarantor").click()
    choose("Guarantor relationship", "Parent")
    choose("Guarantor name format", "Single legal name")
    field(page, "Guarantor single legal name", "Synthetic Browser Parent")
    field(page, "Guarantor email or phone", "synthetic-parent@registry.test")
    field(page, "Effective from (YYYY-MM-DD)", "2025-01-01")
    assigned = click_method(page, "Save guarantor", "change_patient_fact")
    assert assigned["patient_id"] == patient_id and assigned["fact"]["relationship"] == "parent"
    expect(page.get_by_text("Synthetic Browser Parent (Parent)", exact=True)).to_be_visible()
    scoped = click_method(page, "View guarantor details", "read_role_party")
    assert scoped == {"party_id": assigned["fact"]["party_id"], "role_kind": "guarantor",
                      "relationship_id": assigned["fact"]["version_id"], "relationship": "parent",
                      "legal_name": {"single": "Synthetic Browser Parent"}, "effective_on": "2025-01-01"}
    expect(page.get_by_text("Guarantor effective from 2025-01-01", exact=True)).to_be_visible()

    button(page, "Change guarantor").click()
    field(page, "Effective from (YYYY-MM-DD)", "2025-03-01")
    replaced = click_method(page, "Save guarantor", "change_patient_fact")
    assert replaced["fact"]["relationship"] == "self"
    expect(page.get_by_text("Patient (self)", exact=True)).to_be_visible()

    field(page, "As-of date (YYYY-MM-DD)", "2025-02-28")
    historical = click_method(page, "View date", "read_patient")
    assert historical["guarantor"]["party_id"] == assigned["fact"]["party_id"]
    expect(page.get_by_text("Synthetic Browser Parent (Parent)", exact=True)).to_be_visible()
    expect(button(page, "Change guarantor")).to_have_count(0)
    history = click_method(page, "Show version history", "read_patient")
    assert [row["version_id"] for row in history["guarantor_history"]] == [
        assigned["fact"]["version_id"], replaced["fact"]["version_id"],
    ]
    expect(page.get_by_role("heading", name="Guarantor history")).to_be_visible()
    print("Registry staff browser passed parent guarantor assignment, replacement and dated readback.")
    return assigned["fact"]["party_id"]


def verify_existing_guarantor_assignment(browser, patient_id, parent_party):
    def open_record(login):
        context, page = open_staff(browser, login, from_home=True)
        matches = search(page)
        assert [row["patient_id"] for row in matches["items"]] == [patient_id]
        button(page, f"{BROWSER_PATIENT_NAME} Select patient").click()
        click_method(page, "Open patient record", "read_patient")
        return context, page

    def choose(page, label, option):
        page.get_by_role("button", name=re.compile("^" + label)).click()
        page.get_by_role("menuitem", name=option, exact=True).click()

    context, page = open_record(OFFICE_REGISTRAR)
    try:
        button(page, "Verify guarantor assignment").click()
        field(page, "Existing guarantor party reference", parent_party)
        choose(page, "Guarantor name format", "Single legal name")
        field(page, "Guarantor single legal name", "Synthetic Browser Parent")
        field(page, "Effective from (YYYY-MM-DD)", "2025-06-01")
        field(page, "Guarantor evidence source reference", "synthetic-browser-guarantor-source")
        proof = click_method(page, "Confirm guarantor verification", "verify_guarantor_assignment")
        expect(page.get_by_role("group", name=proof["evidence_ref"], exact=True)).to_be_visible()
    finally:
        context.close()

    context, page = open_record(REGISTRAR)
    try:
        expect(button(page, "Verify guarantor assignment")).to_have_count(0)
        button(page, "Change guarantor").click()
        choose(page, "Guarantor relationship", "Parent")
        choose(page, "Guarantor record", "Verified existing person")
        field(page, "Existing guarantor party reference", parent_party)
        field(page, "Guarantor verification reference", proof["evidence_ref"])
        field(page, "Effective from (YYYY-MM-DD)", "2025-06-01")
        assigned = click_method(page, "Save guarantor", "change_patient_fact")
        assert assigned["fact"]["party_id"] == parent_party
        expect(page.get_by_text("Synthetic Browser Parent (Parent)", exact=True)).to_be_visible()
        assert_no_browser_storage(page)
    finally:
        context.close()
    print("Registry staff browser passed verification and assignment of an existing guarantor.")


def register_different_patient(page, original_id):
    registrations = []

    def observe(request):
        if urlsplit(request.url).path == PREFIX + "register_patient":
            registrations.append(request)

    page.on("request", observe)
    try:
        button(page, "Register a different patient").click()
        expect(button(page, "Confirm registration")).to_be_disabled()
        button(page, "Cancel").click()
        assert not registrations

        button(page, "Register a different patient").click()
        expect(button(page, "Confirm registration")).to_be_disabled()
        page.get_by_role("button", name=re.compile("^Reason for separate registration")).click()
        page.get_by_role("menuitem", name="Verified as a different person", exact=True).click()
        new_patient = click_method(page, "Confirm registration", "register_patient")
        assert new_patient["patient_id"] != original_id
        assert len(registrations) == 1
        command = registrations[0].post_data_json["request"]
        assert command["distinct_reason_code"] == "verified_distinct"
        assert command["registration_mode"] == "new_party"
        assert registrations[0].headers["idempotency-key"]
        expect(page.get_by_role("heading", name="Selected patient")).to_be_visible()
        return new_patient
    finally:
        page.remove_listener("request", observe)


def verify_distinct_registration(browser, original_id):
    context, page = open_staff(browser, REGISTRAR, from_home=True)
    try:
        matches = search(page)
        assert [row["patient_id"] for row in matches["items"]] == [original_id]
        new_patient = register_different_patient(page, original_id)
        kept = search(page)
        assert {row["patient_id"] for row in kept["items"]} == {original_id, new_patient["patient_id"]}
    finally:
        context.close()


def verify_nonself_coverage(browser, patient_id):
    def open_record(user):
        context, page = open_staff(browser, user, from_home=True)
        found = search(page)
        assert [row["patient_id"] for row in found["items"]] == [patient_id]
        button(page, f"{BROWSER_PATIENT_NAME} Select patient").click()
        details = click_method(page, "Open patient record", "read_patient")
        assert details["patient_id"] == patient_id
        return context, page

    def choose(page, label, option):
        page.get_by_role("button", name=re.compile("^" + label)).click()
        page.get_by_role("menuitem", name=option, exact=True).click()

    def enter_subscriber(page):
        choose(page, "Subscriber name format", "Single legal name")
        field(page, "Subscriber single legal name", "Synthetic Browser Subscriber")
        field(page, "Subscriber birth date (YYYY-MM-DD)", "1984-04-05")
        choose(page, "Subscriber administrative sex", "Female")

    context, page = open_record(OFFICE_REGISTRAR)
    try:
        expect(button(page, "Add coverage")).to_have_count(0)
        button(page, "Verify subscriber").click()
        enter_subscriber(page)
        field(page, "Verified evidence source reference", "synthetic-browser-subscriber-evidence")
        verification = click_method(page, "Confirm subscriber verification", "verify_coverage_subscriber")
    finally:
        context.close()

    context, page = open_record(REGISTRAR)
    try:
        expect(button(page, "Verify subscriber")).to_have_count(0)
        button(page, "Add coverage").click()
        choose(page, "Payer organization", "Synthetic Denver Payer")
        choose(page, "Coverage priority", "Secondary")
        field(page, "Member ID", "SYNTHETIC-NONSELF-BROWSER")
        choose(page, "Coverage subscriber", "Use a new verification")
        enter_subscriber(page)
        field(page, "Subscriber verification reference", verification["evidence_ref"])
        field(page, "Effective from (YYYY-MM-DD)", "2025-04-01")
        saved = click_method(page, "Save coverage", "change_patient_fact")
        assert saved["fact"]["values"]["subscriber"]["administrative_sex"] == "female"
        expect(page.get_by_text("Subscriber: Synthetic Browser Subscriber", exact=True)).to_be_visible()
        expect(page.get_by_text("Patient relationship: child", exact=True)).to_be_visible()
        subscriber_party = saved["fact"]["values"]["subscriber_party_id"]
        lineage = saved["fact"]["fact_id"]
        page.get_by_role("button", name="End coverage", exact=True).nth(1).click()
        field(page, "Effective from (YYYY-MM-DD)", "2025-05-01")
        ended = click_method(page, "Save coverage", "change_patient_fact")
        assert ended["fact"]["fact_id"] == lineage and not ended["fact"]["active"]
        assert_no_browser_storage(page)
    finally:
        context.close()

    context, page = open_record(OFFICE_REGISTRAR)
    try:
        button(page, "Verify subscriber").click()
        enter_subscriber(page)
        field(page, "Existing party reference (optional)", subscriber_party)
        field(page, "Verified evidence source reference", "synthetic-browser-current-subscriber-evidence")
        fresh = click_method(page, "Confirm subscriber verification", "verify_coverage_subscriber")
        assert fresh["evidence_ref"] != verification["evidence_ref"]
        expect(page.get_by_role("group", name=fresh["evidence_ref"], exact=True)).to_be_visible()
    finally:
        context.close()

    context, page = open_record(REGISTRAR)
    try:
        history = click_method(page, "Show version history", "read_patient")
        prior_versions = [row for row in history["coverage_history"] if row["fact_id"] == lineage]
        assert len(prior_versions) == 2 and prior_versions[-1]["active"] is False
        page.mouse.move(720, 900)
        page.mouse.wheel(0, 1200)
        button(page, "Reactivate coverage").click()
        field(page, "Subscriber verification reference", fresh["evidence_ref"])
        field(page, "Effective from (YYYY-MM-DD)", "2025-06-01")
        restored = click_method(page, "Save coverage", "change_patient_fact")
        assert restored["fact"]["fact_id"] == lineage and restored["fact"]["active"]
        assert restored["fact"]["values"] == saved["fact"]["values"]
        field(page, "As-of date (YYYY-MM-DD)", "2025-05-15")
        gap = click_method(page, "View date", "read_patient")
        assert all(row["fact_id"] != lineage for row in gap["coverages"])
        verify_scheduled_coverage(page)
        assert_no_browser_storage(page)
    finally:
        context.close()
    print("Registry staff browser passed verified subscriber coverage and same-party restoration.")


def verify_scheduled_coverage(page):
    """PR-07-L97. Correct a scheduled policy while the prior version is in force."""
    click_method(page, "View current record", "read_patient")
    current = click_method(page, "Hide version history", "read_patient")
    primary, secondary = current["coverages"]
    assert primary["values"]["priority"] == "primary"
    assert primary["values"]["member_id"] == BROWSER_PATIENT_MEMBER_ID
    start = date.fromisoformat(current["facts_as_of"]) + timedelta(days=30)
    through = (start + timedelta(days=90)).isoformat()
    button(page, "Revise coverage").first.click()
    field(page, "Member ID", BROWSER_PATIENT_SCHEDULED_MEMBER_ID)
    field(page, "Effective from (YYYY-MM-DD)", start.isoformat())
    field(page, "Effective through (optional YYYY-MM-DD)", through)
    planned = click_method(page, "Save coverage", "change_patient_fact")["fact"]
    assert planned["fact_id"] == primary["fact_id"]
    assert planned["version_id"] != primary["version_id"]

    history = click_method(page, "Show history to edit coverage", "read_patient")
    assert history["coverages"][0]["version_id"] == primary["version_id"]
    planned_row, = (v for v in history["coverage_history"] if v["version_id"] == planned["version_id"])
    assert planned_row["effective_on"] == start.isoformat() and planned_row["active"]
    assert not planned_row["superseded"]

    # The Flutter list builds the latest history row only when scrolled into view.
    def scroll_record(down):
        page.mouse.move(720, 900)
        page.mouse.wheel(0, 4000 if down else -4000)
        page.evaluate("() => new Promise(done => requestAnimationFrame(() => requestAnimationFrame(done)))")

    # Only the unchanged secondary policy can still be edited from the current list.
    expect(button(page, "Revise coverage")).to_have_count(1)
    expect(button(page, "End coverage")).to_have_count(1)
    scroll_record(True)
    button(page, "Revise scheduled coverage").click()
    scroll_record(False)
    member = page.get_by_role("textbox", name="Member ID", exact=True)
    # Flutter attaches the editable value when the field receives focus.
    member.click()
    expect(member).to_be_focused()
    expect(member).to_have_value(BROWSER_PATIENT_SCHEDULED_MEMBER_ID)
    field(page, "Member ID", BROWSER_PATIENT_FUTURE_MEMBER_ID)
    corrected = click_method(page, "Save coverage", "change_patient_fact")["fact"]
    assert corrected["fact_id"] == planned["fact_id"]
    assert corrected["version_id"] not in {primary["version_id"], planned["version_id"]}
    assert corrected["effective_on"] == start.isoformat() and corrected["effective_through"] == through
    expect(button(page, "End coverage")).to_be_enabled()
    scroll_record(True)
    expect(button(page, "Revise scheduled coverage")).to_have_count(1)
    scroll_record(False)

    field(page, "As-of date (YYYY-MM-DD)", start.isoformat())
    future = click_method(page, "View date", "read_patient")
    assert future["coverages"][0]["version_id"] == corrected["version_id"]
    assert future["coverages"][0]["values"]["member_id"] == BROWSER_PATIENT_FUTURE_MEMBER_ID
    assert future["coverages"][1] == secondary
    expect(button(page, "View current record")).to_be_enabled()
    expect(button(page, "Revise coverage")).to_have_count(0)
    scroll_record(True)
    expect(page.get_by_text(f"Member ID: {BROWSER_PATIENT_FUTURE_MEMBER_ID}", exact=True).last).to_be_visible()
    expect(button(page, "Revise scheduled coverage")).to_have_count(0)
    scroll_record(False)
    today = click_method(page, "View current record", "read_patient")
    assert today["coverages"] == [
        {**primary, "effective_through": (start - timedelta(days=1)).isoformat()}, secondary,
    ]
    prior, = (v for v in today["coverage_history"] if v["version_id"] == planned["version_id"])
    assert prior["superseded"] and prior["values"]["member_id"] == BROWSER_PATIENT_SCHEDULED_MEMBER_ID
    print("Registry staff browser passed scheduled coverage correction and current coverage preservation.")


def verify_guarantor_registration(browser):
    def find_guarantor(page):
        page.get_by_role("checkbox", name="Patient uses one legal name").click()
        field(page, "Legal name", "Synthetic Browser Guarantor")
        field(page, "Birth date (YYYY-MM-DD)", "1990-01-15")
        result = click_method(page, "Search patients", "search_candidates")
        assert result["items"] == [] and len(result["guarantors"]) == 1
        expect(page.get_by_role("group", name=re.compile("^Synthetic Browser Guarantor"))).to_be_visible()

    context, page = open_staff(browser, OFFICE_REGISTRAR, from_home=True)
    try:
        find_guarantor(page)
        expect(button(page, "Register this guarantor")).to_have_count(0)
        button(page, "Verify identity").click()
        expect(button(page, "Confirm verification")).to_be_disabled()
        field(page, "Source evidence reference", "synthetic-browser-review-artifact")
        evidence = click_method(page, "Confirm verification", "verify_guarantor_match")
        assert evidence["evidence_ref"]
        assert_no_browser_storage(page)
    finally:
        context.close()

    context, page = open_staff(browser, REGISTRAR, from_home=True)
    try:
        find_guarantor(page)
        expect(button(page, "Verify identity")).to_have_count(0)
        button(page, "Register this guarantor").click()
        field(page, "Verification reference", evidence["evidence_ref"])
        registered = click_method(page, "Add patient role", "register_patient")
        assert registered["party_id"] == "synthetic-bound-guarantor-browser"
        expect(page.get_by_role("heading", name="Selected patient")).to_be_visible()
        assert_no_browser_storage(page)
    finally:
        context.close()
    print("Registry staff browser passed named guarantor verification and patient-role promotion.")


def verify_patient_communication(browser, patient_id):
    context, page = open_staff(browser, REGISTRAR, from_home=True)
    try:
        search(page)
        button(page, f"{BROWSER_PATIENT_NAME} Select patient").click()
        record = click_method(page, "Open patient record", "read_patient")
        assert record["patient_id"] == patient_id and "communication_instructions" not in record
        projected = click_method(page, "View patient communication instructions", "read_patient")
        assert projected["communication_instructions"] == []
        button(page, "Record patient instruction").click()
        field(page, "Instruction effective date (YYYY-MM-DD)", "2025-01-05")
        field(page, "Instruction source reference", "synthetic-browser-patient-consent")
        page.get_by_role("checkbox", name="No text messages").click()
        field(page, "Authorized alternate phone (optional)", "202-555-0130")
        created = click_method(page, "Save communication instruction", "change_patient_fact")["fact"]
        expect(page.get_by_text("202-555-0130", exact=True)).to_be_visible()

        button(page, "Revise patient instruction").click()
        field(page, "Instruction source reference", "synthetic-browser-patient-new-phone")
        field(page, "Instruction effective date (YYYY-MM-DD)", "2025-02-01")
        field(page, "Authorized alternate phone (optional)", "202-555-0131")
        revised = click_method(page, "Save communication instruction", "change_patient_fact")["fact"]
        assert revised["fact_id"] == created["fact_id"] and revised["version_id"] != created["version_id"]
        expect(page.get_by_text("202-555-0131", exact=True)).to_be_visible()

        history = click_method(page, "Show version history", "read_patient")
        assert {row["version_id"] for row in history["communication_instruction_history"]} == {
            created["version_id"], revised["version_id"],
        }
        field(page, "As-of date (YYYY-MM-DD)", "2025-01-31")
        earlier = click_method(page, "View date", "read_patient")
        assert [row["version_id"] for row in earlier["communication_instructions"]] == [created["version_id"]]
        expect(button(page, "Revise patient instruction")).to_have_count(0)
        click_method(page, "View current record", "read_patient")
        button(page, "End patient instruction").click()
        field(page, "First inactive date (YYYY-MM-DD)", "2025-03-01")
        ended = click_method(page, "End communication instruction", "change_patient_fact")["fact"]
        assert ended["fact_id"] == created["fact_id"] and not ended["active"]
        expect(page.get_by_text("No current patient instructions.", exact=True)).to_be_visible()
        assert_no_browser_storage(page)
    finally:
        context.close()

    context, page = open_staff(browser, OFFICE_REGISTRAR, from_home=True)
    try:
        search(page)
        button(page, f"{BROWSER_PATIENT_NAME} Select patient").click()
        record = click_method(page, "Open patient record", "read_patient")
        assert record["patient_id"] == patient_id and "communication_instructions" not in record
        expect(button(page, "View patient communication instructions")).to_have_count(0)
        expect(button(page, "Record patient instruction")).to_have_count(0)
        assert_no_browser_storage(page)
    finally:
        context.close()
    print("Registry staff browser passed patient communication history and denied disclosure without the grant.")


def verify_guarantor_contact_review(browser):
    context, page = open_staff(browser, REGISTRAR, from_home=True)
    try:
        page.get_by_role("checkbox", name="Patient uses one legal name").click()
        field(page, "Legal name", "Synthetic Browser Guarantor Child")
        field(page, "Birth date (YYYY-MM-DD)", "2014-02-01")
        click_method(page, "Search patients", "search_candidates")
        button(page, "Synthetic Browser Guarantor Child Select patient").click()
        click_method(page, "Open patient record", "read_patient")
        instructions = click_method(page, "View guarantor communication instructions", "read_guarantor_communication")
        assert instructions["communication_instructions"][0]["values"]["restrictions"] == ["no_home_mail"]
        expect(page.get_by_text("synthetic.guarantor-updated@registry.test", exact=True)).to_be_visible()
        button(page, "Record guarantor instruction").click()
        page.get_by_role("checkbox", name="No voicemail").click()
        field(page, "Instruction source reference", "synthetic-browser-guarantor-consent")
        saved = click_method(page, "Save communication instruction", "change_patient_fact")
        assert saved["fact"]["values"]["restrictions"] == ["no_voicemail"]
        restored = click_method(page, "View guarantor communication instructions", "read_guarantor_communication")
        assert saved["fact"]["version_id"] in {row["version_id"] for row in restored["communication_instructions"]}

        work = click_method(page, "View held contacts", "list_contact_holds")
        assert len(work["items"]) == 1 and work["items"][0]["channel"] == "postal_mail"
        button(page, "Review held contact").click()
        page.get_by_role("button", name=re.compile("^Approved contact channel")).click()
        page.get_by_role("menuitem", name="Email", exact=True).click()
        reviewed = click_method(page, "Approve contact channel", "review_contact_hold")
        assert reviewed["channel"] == "email"
        expect(page.get_by_text("No open contact holds.", exact=True)).to_be_visible()
        assert_no_browser_storage(page)
    finally:
        context.close()
    print("Registry staff browser passed guarantor instructions and review of a held contact.")


def open_coverage_patient(page):
    page.get_by_role("checkbox", name="Patient uses one legal name").click()
    field(page, "Legal name", "Synthetic Staff Coverage Patient")
    field(page, "Birth date (YYYY-MM-DD)", "1990-01-15")
    search_result = click_method(page, "Search patients", "search_candidates")
    assert [item["patient_id"] for item in search_result["items"]] == [AUTHORITY_PATIENT]
    button(page, "Synthetic Staff Coverage Patient Select patient").click()
    record = click_method(page, "Open patient record", "read_patient")
    assert record["patient_id"] == AUTHORITY_PATIENT
    return record


def verify_stale_coverage_rejection(browser, review_id, original):
    def snapshot():
        context, page = open_staff(browser, AUTHORITY_STAFF, from_home=True, office=AUTHORITY_OFFICE)
        try:
            record = open_coverage_patient(page)
            assert record["coverages"] == original and record["guarantor"]["relationship"] == "self"
            history = click_method(page, "Show version history", "read_patient")
            assert history["revision"] == record["revision"]
            assert_no_browser_storage(page)
            return record["revision"], history["coverage_history"]
        finally:
            context.close()

    before = snapshot()
    context, page = open_staff(browser, OFFICE_REGISTRAR, from_home=True, office=AUTHORITY_OFFICE)
    try:
        queue = click_method(page, "Coverage reviews", "list_coverage_reviews")
        assert [item["review_id"] for item in queue["items"]] == [review_id]
        stale = click_method(page, "View coverage review", "read_review")
        assert stale["stale_proposal"] and not stale["can_decide"] and stale["can_reject"]
        expect(page.get_by_text("The patient record changed. Submit a new proposal.", exact=True)).to_be_visible()
        expect(button(page, "Approve coverage change")).to_have_count(0)
        rejected = click_method(page, "Reject coverage change", "decide_review")
        assert rejected["status"] == "rejected" and rejected["review_id"] == review_id
        expect(page.get_by_text("No open coverage reviews.", exact=True)).to_be_visible()
        assert_no_browser_storage(page)
    finally:
        context.close()

    assert snapshot() == before


def verify_coverage_review_office(browser):
    context, page = open_staff(browser, AUTHORITY_STAFF, from_home=True, office=AUTHORITY_OFFICE)
    try:
        current = open_coverage_patient(page)
        assert "coverage_review_request" in current["staff_actions"]
        button(page, "Request coverage correction").click()
        field(page, "Effective from (YYYY-MM-DD)", "2025-03-01")
        field(page, "Member ID", "SYNTHETIC-STAFF-REVIEW-1234")
        submitted = click_method(page, "Submit coverage for review", "open_review")
        assert submitted["status"] == "pending" and submitted["route"] == "independent"
        expect(page.get_by_text("Member ID: SYNTHETIC-STAFF-REVIEW-1234", exact=True)).to_have_count(0)
        expect(page.get_by_text("Member ID: SYNTHETIC-OWN-FOR-BROWSER", exact=True)).to_be_visible()
        assert_no_browser_storage(page)
    finally:
        context.close()

    context, page = open_staff(browser, OFFICE_REGISTRAR, from_home=True, office=AUTHORITY_OFFICE)
    try:
        expect(page.get_by_role("heading", name="Find a patient")).to_have_count(0)
        queue = click_method(page, "Coverage reviews", "list_coverage_reviews")
        assert [item["review_id"] for item in queue["items"]] == [submitted["review_id"]]
        masked = click_method(page, "View coverage review", "read_review")
        assert masked["proposed_action"]["values"]["member_id_suffix"] == "1234"
        expect(page.get_by_text("Member ID ending in 1234", exact=True)).to_be_visible()
        expect(page.get_by_text("SYNTHETIC-STAFF-REVIEW-1234", exact=True)).to_have_count(0)
        result = click_method(page, "Approve coverage change", "decide_review")
        assert result["status"] == "approved"
        expect(page.get_by_text("No open coverage reviews.", exact=True)).to_be_visible()
        assert_no_browser_storage(page)
    finally:
        context.close()

    context, page = open_staff(browser, AUTHORITY_STAFF, from_home=True, office=AUTHORITY_OFFICE)
    try:
        applied = open_coverage_patient(page)
        assert [row["values"]["member_id"] for row in applied["coverages"]] == ["SYNTHETIC-STAFF-REVIEW-1234"]
        expect(page.get_by_text("Member ID: SYNTHETIC-STAFF-REVIEW-1234", exact=True)).to_be_visible()
        assert applied["guarantor"]["relationship"] == "parent"
        # Approving the guarantor change below advances the patient revision first.
        button(page, "Request coverage correction").click()
        field(page, "Effective from (YYYY-MM-DD)", "2025-03-03")
        field(page, "Member ID", BROWSER_PATIENT_SCHEDULED_MEMBER_ID)
        competing = click_method(page, "Submit coverage for review", "open_review")
        assert competing["status"] == "pending" and competing["route"] == "independent"
        expect(page.locator("flt-semantics").get_by_text("Coverage change sent for review.", exact=True)).to_be_visible()
        button(page, "Request guarantor change").click()
        field(page, "Effective from (YYYY-MM-DD)", "2025-03-02")
        guarantor_review = click_method(page, "Submit guarantor change for review", "open_review")
        assert guarantor_review["status"] == "pending" and guarantor_review["route"] == "independent"
        confirmation = page.locator("flt-semantics").get_by_text("Guarantor change sent for review.", exact=True)
        expect(confirmation).to_be_visible()
        page.get_by_role("button", name=re.compile("^Back")).click()
        click_method(page, "Guarantor reviews", "list_guarantor_reviews")
        proposal = click_method(page, "View guarantor review", "read_review")
        assert not proposal["can_decide"] and proposal["proposed_action"]["values"]["relationship"] == "self"
        expect(button(page, "Approve guarantor change")).to_have_count(0)
        assert_no_browser_storage(page)
    finally:
        context.close()

    context, page = open_staff(browser, AUTHORITY_GUARANTOR_REVIEWER, from_home=True, office=AUTHORITY_OFFICE)
    try:
        expect(button(page, "Coverage reviews")).to_have_count(0)
        queue = click_method(page, "Guarantor reviews", "list_guarantor_reviews")
        assert [item["review_id"] for item in queue["items"]] == [guarantor_review["review_id"]]
        proposal = click_method(page, "View guarantor review", "read_review")
        expect(page.get_by_text("Relationship: Patient (self)", exact=True)).to_be_visible()
        assert proposal["can_decide"]
        decided = click_method(page, "Approve guarantor change", "decide_review")
        assert decided["status"] == "approved"
        expect(page.get_by_text("No open guarantor reviews.", exact=True)).to_be_visible()
        assert_no_browser_storage(page)
    finally:
        context.close()

    verify_stale_coverage_rejection(browser, competing["review_id"], applied["coverages"])

    context, page = open_staff(browser, OTHER_REGISTRAR, from_home=True, office=AUTHORITY_OFFICE)
    try:
        expect(page.get_by_role("heading", name="Find a patient")).to_have_count(0)
        expect(button(page, "Coverage reviews")).to_have_count(0)
        expect(button(page, "Guarantor reviews")).to_have_count(0)
        notices = click_method(page, "Accountant notices", "list_review_notices")
        notice, = notices["items"]
        assert not any(key in notice for key in ("patient_id", "proposed_action", "member_id"))
        result = click_method(page, "Acknowledge notice", "acknowledge_review_notice")
        assert result == {"notice_id": notice["notice_id"], "status": "acknowledged"}
        expect(page.get_by_text("No open accountant notices.", exact=True)).to_be_visible()
        assert_no_browser_storage(page)
    finally:
        context.close()
    print("Registry staff browser passed own coverage submission, masked approval and accountant acknowledgement.")
    print("Registry staff browser passed protected guarantor submission and named independent approval.")


def verify_owner_workspace(browser):
    def open_as(user):
        return open_staff(browser, user, practice=FUTURE_SCOPE_ENTITY)

    def owner_field(page, label, value):
        # The web engine can replace its focused input as a dialog settles.
        target = page.get_by_role("textbox", name=label, exact=True)
        target.click()
        expect(target).to_be_focused()
        for _ in range(3):
            target.press("ControlOrMeta+a")
            target.press_sequentially(value, delay=15)
            if target.input_value() == value:
                break
        expect(target).to_have_value(value)

    def record(page, party, day):
        button(page, "Record owner").click()
        owner_field(page, "Owner party reference", party)
        owner_field(page, "First active date (YYYY-MM-DD)", day)
        owner_field(page, "Evidence reference", "synthetic-browser-owner-source")
        return click_method(page, "Save owner record", "change_owner_link")

    def owner_card(page, link):
        reference = link["owner_link_id"][-8:]
        return page.get_by_role("group", name=re.compile(f"^Ownership record {reference}"))

    def review(page, ticket, *, can_decide):
        queue = click_method(page, "Owner reviews", "list_owner_link_reviews")
        selected, = queue["items"]
        assert selected["review_id"] == ticket["review_id"] and "proposal" not in selected
        detail = click_method(page, "View owner review", "read_owner_link_review")
        assert detail["can_decide"] is can_decide

    context, page = open_as(REGISTRAR)
    try:
        click_method(page, "Practice owners", "list_owner_links")
        own = record(page, OWNER_SOLE_PARTY, "2025-11-01")
        owner_card(page, own).get_by_role("button", name="Correct start date").click()
        owner_field(page, "First active date (YYYY-MM-DD)", "2025-11-02")
        owner_field(page, "Evidence reference", "synthetic-browser-owner-date")
        proposed = click_method(page, "Submit for review", "open_owner_link_review")
        assert proposed["status"] == "pending" and proposed["route"] == "independent"
        page.reload()
        select_office(page, practice=FUTURE_SCOPE_ENTITY)
        review(page, proposed, can_decide=False)
        expect(button(page, "Approve owner review")).to_have_count(0)
        expect(button(page, "Reject owner review")).to_have_count(0)
        assert_no_browser_storage(page)
    finally:
        context.close()

    context, page = open_as(OFFICE_REGISTRAR)
    try:
        review(page, proposed, can_decide=True)
        result = click_method(page, "Reject owner review", "decide_owner_link_review")
        assert result["status"] == "rejected"
    finally:
        context.close()

    context, page = open_as(REGISTRAR)
    try:
        links = click_method(page, "Practice owners", "list_owner_links")
        saved, = [item for item in links["items"] if item["owner_link_id"] == own["owner_link_id"]]
        assert saved["effective_on"] == "2025-11-01" and saved["requires_own_review"]
        added = record(page, OWNER_BROWSER_PARTY, "2025-11-01")
        owner_card(page, added).get_by_role("button", name="End ownership").click()
        owner_field(page, "First inactive date (YYYY-MM-DD)", "2025-12-01")
        owner_field(page, "Evidence reference", "synthetic-browser-owner-error-evidence")
        page.get_by_role("button", name=re.compile("^Ending reason")).click()
        page.get_by_role("menuitem", name="Recorded in error", exact=True).click()
        owner_field(page, "Describe the ownership error", "Synthetic owner registration correction")
        error_review = click_method(page, "Submit for review", "open_owner_link_review")
        assert error_review["status"] == "pending"
    finally:
        context.close()

    context, page = open_as(OFFICE_REGISTRAR)
    try:
        review(page, error_review, can_decide=True)
        result = click_method(page, "Approve owner review", "decide_owner_link_review")
        assert result["status"] == "approved"
    finally:
        context.close()

    context, page = open_as(OTHER_REGISTRAR)
    try:
        expect(button(page, "Practice owners")).to_have_count(0)
        expect(button(page, "Owner reviews")).to_have_count(0)
        expect(button(page, "Search patients")).to_have_count(0)
        work = click_method(page, "Owner notice work", "list_owner_notice_work")
        assert len(work["items"]) == len({item["work_id"] for item in work["items"]}) == 3
        assert {item["review_id"] for item in work["items"]} == {error_review["review_id"]}
        assert {item["owner_roster"] for item in work["items"]} == {result["owner_roster"]}
        assert all(set(item) == {"work_id", "review_id", "owner_roster", "status"} for item in work["items"])
        for item in work["items"]:
            assert item["status"] == "open"
            reference = item["work_id"][-8:]
            row = page.get_by_role("group", name=re.compile(f"^Notice work {reference}"))
            expect(row).to_be_visible()
            assert "Notice undelivered" in row.aria_snapshot()
        assert_no_browser_storage(page)
    finally:
        context.close()
    sample = work["items"][0]
    fixture = HttpSession(BASE, SITE)
    fixture.login(SYSTEM_MANAGER, os.environ["REGISTRY_TEST_PASSWORD"])
    run_audit_fixture(fixture, "inspect-browser-owner-notices", patient_id=error_review["review_id"])
    run_audit_fixture(fixture, "age-owner-delivery", patient_id=sample["work_id"])
    context, page = open_as(REGISTRAR)
    try:
        overdue = click_method(page, "Overdue owner work", "list_owner_escalations")
        item, = overdue["items"]
        assert item["work_id"] == sample["work_id"] and item["kind"] == "owner_delivery"
        reference = item["work_id"][-8:]
        row = page.get_by_role("group", name=re.compile(f"^Overdue work {reference}"))
        expect(row).to_be_visible()
        assert "Notice undelivered" in row.aria_snapshot()
        expect(button(page, "Approve owner review")).to_have_count(0)
        expect(button(page, "Reject owner review")).to_have_count(0)
    finally:
        context.close()
    print("Registry staff browser passed owner recording, independent rejection and approval, and accountant oversight.")
    print("Registry staff browser passed scoped overdue ownership work with no decision controls.")


def verify_staff_identity_group(browser):
    context, page = open_staff(browser, REGISTRAR)
    page.get_by_role("checkbox", name="Patient uses one legal name").click()
    field(page, "Legal name", LINKED_NAME["single"])
    field(page, "Birth date (YYYY-MM-DD)", SYNTHETIC_DOB)
    found = click_method(page, "Search patients", "search_candidates")
    assert found["items"] == []
    matched, = found["guarantors"]
    group = matched["identity_group"]
    assert any(member["legal_name"] == LINKED_NAME and member["role_kind"] == "guarantor"
               for member in group["members"])
    assert {member["role_kind"] for member in group["members"]} == {"patient", "guarantor"}
    expect(page.get_by_role("heading", name="Linked records")).to_have_count(1)
    expect(page.get_by_text("Synthetic Linked Role Staff Record", exact=True)).to_have_count(0)
    button(page, "Synthetic Staff Coverage Patient Patient record").click()
    read = click_method(page, "Open patient record", "read_patient")
    assert read["patient_id"] == AUTHORITY_PATIENT and read["identity_group"] == group
    label = f"{LINKED_NAME['single']} Guarantor record"
    expect(page.get_by_text(label, exact=True)).to_be_visible()
    assert_no_browser_storage(page)
    context.close()
    print("Registry staff browser passed linked identity search and labeled record display.")


def verify_identity_review_workflow(browser):
    manager = HttpSession(BASE, SITE)
    manager.login(SYSTEM_MANAGER, os.environ["REGISTRY_TEST_PASSWORD"])
    run_audit_fixture(manager, "seed-browser-identity-review")
    proposer_context, proposer = open_staff(browser, REGISTRAR)
    reviewer_context, reviewer = open_staff(browser, GUARANTOR_READER)
    independent_context, independent = open_staff(browser, OFFICE_REGISTRAR)

    def comparison(page, review_id):
        queued = click_method(page, "Identity reviews", "list_identity_reviews")
        assert any(item["review_id"] == review_id for item in queued["items"])
        row = page.get_by_role("group", name=f"Review {review_id[:8]}", exact=True)
        return click_method(page, "Compare records", "read_review", within=row)

    try:
        proposer.get_by_role("checkbox", name="Patient uses one legal name").click()
        field(proposer, "Legal name", BROWSER_REVIEW_NAME["single"])
        field(proposer, "Birth date (YYYY-MM-DD)", SYNTHETIC_DOB)
        found = click_method(proposer, "Search patients", "search_candidates")
        assert [item["patient_id"] for item in found["items"]] == [BROWSER_REVIEW_PATIENT]
        assert found["items"][0]["identity_selection"] and found["guarantors"][0]["identity_selection"]
        button(proposer, "Select patient for review").click()
        button(proposer, "Select guarantor for review").click()
        button(proposer, "Propose same-person link").click()
        field(proposer, "Evidence reference", "synthetic-browser-matching-evidence")
        proposal = click_method(proposer, "Submit identity review", "open_review")
        assert proposal["status"] == "pending"
        assert not comparison(proposer, proposal["review_id"])["can_decide"]
        expect(button(proposer, "Approve link")).to_have_count(0)
        proposer.get_by_role("button", name=re.compile("^Back")).click()
        proposer.get_by_role("button", name=re.compile("^Back")).click()

        shown = comparison(reviewer, proposal["review_id"])
        assert shown["can_decide"] and shown["source_ref"] == "synthetic-browser-matching-evidence"
        assert {tuple(party["role_kinds"]) for party in shown["parties"]} == {("patient",), ("guarantor",)}
        expect(button(reviewer, "Approve link")).to_be_disabled()
        reviewer.get_by_role("checkbox", name="I verified the matching identity evidence").click()
        approved = click_method(reviewer, "Approve link", "decide_review")
        assert approved["status"] == "approved" and approved["edge_id"]
        reviewer.get_by_role("button", name=re.compile("^Back")).click()
        reviewer.get_by_role("button", name=re.compile("^Back")).click()

        button(proposer, f"{BROWSER_REVIEW_NAME['single']} Select patient").click()
        edges = click_method(proposer, "Active identity links", "list_active_identity_links")
        assert [row["edge_id"] for row in edges["items"]] == [approved["edge_id"]]
        button(proposer, "Propose ending").click()
        proposer.get_by_role("button", name=re.compile("^Ending reason")).click()
        proposer.get_by_role("menuitem", name="Link was mistaken", exact=True).click()
        field(proposer, "Evidence reference", "synthetic-browser-ending-evidence")
        ending = click_method(proposer, "Submit identity review", "open_review")
        assert ending["status"] == "pending"
        comparison(reviewer, ending["review_id"])
        reviewer.get_by_role("checkbox", name="I verified the evidence for ending this link").click()
        ended = click_method(reviewer, "Approve ending", "decide_review")
        assert ended["edge_id"] == approved["edge_id"] and ended["split_review_id"]

        queue = click_method(independent, "Separated-record reviews", "list_split_reviews")
        case_id = ended["split_review_id"]
        assert any(item["review_id"] == case_id for item in queue["items"])
        row = independent.get_by_role("group", name=f"Review {case_id[:8]}", exact=True)
        case = click_method(independent, "View separated pairs", "read_review", within=row)
        pairs = case["pairs"]
        assert len(pairs) == 1 and pairs[0]["state"] == "open"
        details = click_method(independent, "Compare pair", "read_review")
        assert details["pair_id"] == pairs[0]["pair_id"] and details["can_decide"]
        assert details["charge_state"] == "held"
        field(independent, "Distinct identity evidence reference", "synthetic-browser-distinct-evidence")
        independent.get_by_role("checkbox", name="I verified that these are different people").click()
        released = click_method(independent, "Release pair protections", "decide_review")
        assert released["status"] == "resolved" and released["pair_state"] == "released"
        assert released["charge_state"] == "held"
        assert_no_browser_storage(independent)
        run_audit_fixture(manager, "inspect-browser-identity-review", patient_id=approved["edge_id"])
    finally:
        proposer_context.close()
        reviewer_context.close()
        independent_context.close()
    print("Registry staff browser passed named link, ending, and independent split comparison decisions.")


def verify_booked_duplicate_hold(proposer, reviewer, registrar, link_signer, manager, scope, comparison):
    """PR-15-L364. Keep the competing booking in place through both reloads."""
    pair = (BOOKED_DUPLICATE, BOOKED_STAYING)
    link = {**scope, "kind": "same_person_link"}
    linked = api_ok(registrar, "open_review", {**link, "proposed_action": {
        "party_ids": [patient + "-party" for patient in pair],
        "source_ref": "synthetic-booked-comparison-evidence",
    }}, key="synthetic-link-booked-duplicate")
    target = {**link, "review_id": linked["review_id"]}
    compared = api_ok(link_signer, "read_review", target)
    api_ok(link_signer, "decide_review", {
        **target, "review_revision": compared["review_revision"], "comparison": compared["comparison"],
        "decision": "approve", "confirmed_evidence": True,
    })

    def patients():
        return [api_ok(registrar, "read_patient", {**scope, "patient_id": patient}) for patient in pair]

    original = patients()
    assert all(item["active"] for item in original)
    draft = {**scope, "kind": "duplicate_retirement", "proposed_action": {
        "duplicate_patient_id": BOOKED_DUPLICATE, "staying_patient_id": BOOKED_STAYING,
        "expected_duplicate_revision": original[0]["revision"], "expected_staying_revision": original[1]["revision"],
        "effective_on": "2025-06-02",
    }}
    opened = api_ok(registrar, "open_review", draft, key="synthetic-booked-duplicate-proposal")
    reviewer.reload()
    select_office(reviewer)
    current = comparison(reviewer, opened["review_id"])
    assert current["can_decide"] and current["comparison"]
    reviewer.get_by_role("checkbox", name="I compared the records and confirmed which one stays").click()

    office, = [item for item in api_ok(registrar, "staff_contexts", {})["contexts"]
               if item["practice_id"] == scope["practice_id"] and item["office_label"] == SCOPE_OFFICE]
    day = {**scope, "office_id": office["office_id"], "day": "2099-02-09"}
    location = api_ok(registrar, "list_sessions", day)["locations"][0]["location_id"]
    booking = api_ok(registrar, "book_session", {
        **day, "provider_id": "synthetic-rendering-clinician", "patient_id": BOOKED_DUPLICATE, "location_id": location, "time": "09:10", "mode": "in-person",
    }, key="synthetic-booked-duplicate-visit")
    held = click_method(reviewer, "Approve retirement", "retire_duplicate", conflict="future_appointment")
    work = held["work_id"]
    assert work and work != current["relationship_work_id"]
    expect(reviewer.get_by_text(re.compile(f"Work reference {work}"))).to_be_visible()
    refreshed = click_method(reviewer, "Reload comparison", "read_review")
    assert refreshed["blocker"] == "future_appointment" and refreshed["stale_proposal"]
    assert not refreshed["can_decide"] and refreshed["comparison"] is None
    expect(reviewer.get_by_text(re.compile("future appointment"))).to_be_visible()
    expect(button(reviewer, "Approve retirement")).to_have_count(0)
    expect(button(reviewer, "Decline retirement")).to_have_count(0)

    retry = api_error(registrar, "open_review", draft, status=409, code="future_appointment",
                      key="synthetic-booked-duplicate-retry")
    assert retry["work_id"] == work
    # Use the same overdue work for successful paging and the later change of access.
    run_audit_fixture(manager, "seed-overdue-queue")
    verify_duplicate_work_queue(proposer, registrar, scope, work)
    assert api_ok(registrar, "list_sessions", day)["sessions"] == [booking]
    assert booking["patient_id"] == BOOKED_DUPLICATE and booking["time"] == "09:10"
    for before, after in zip(original, patients(), strict=True):
        assert after["active"] and after["revision"] == before["revision"] and after["party_id"] == before["party_id"]
    run_audit_fixture(manager, "inspect-booked-duplicate-hold", patient_id=work)
    verify_queue_scope_change(proposer, manager, work)
    print("PASS: Future booking blocked the pending signature, survived reload and kept one owned work item")


def verify_duplicate_work_queue(proposer, registrar, scope, work):
    proposer.set_viewport_size({"width": 1440, "height": 6500})
    snapshots = []
    for _ in range(2):
        proposer.reload()
        select_office(proposer)
        result = click_method(proposer, "Duplicate record work", "list_duplicate_work")
        items = list(result["items"])
        assert len(items) == 25 and result["next_cursor"]
        first_id = items[0]["work_id"]
        cursors = set()
        while result["next_cursor"]:
            assert result["next_cursor"] not in cursors
            cursors.add(result["next_cursor"])
            result = click_method(proposer, "Load more", "list_duplicate_work")
            items.extend(result["items"])
        ids = [item["work_id"] for item in items]
        assert len(ids) == len(set(ids)) and len(ids) > 25
        overdue = {f"0000-synthetic-overdue-{index:02d}" for index in range(1, 27)}
        assert overdue <= set(ids)
        expect(proposer.get_by_text(f"Work reference {ids[-1]}", exact=True)).to_be_visible()
        expect(proposer.get_by_text(f"Work reference {first_id}", exact=True)).to_be_visible()
        expect(button(proposer, "Load more")).to_have_count(0)
        row, = [entry for entry in items if entry["work_id"] == work]
        assert all(set(item) == {"work_id", "kind", "reason_code", "owner_roster", "status", "past_due", "due_at"}
                   for item in items)
        assert row["kind"] == "retirement_hold" and row["reason_code"] == "future_appointment"
        assert row["owner_roster"] == "synthetic-registered-practice-roster" and row["status"] == "open"
        assert row["due_at"] and not row["past_due"]
        expect(proposer.get_by_text(f"Work reference {work}", exact=True)).to_be_visible()
        expect(proposer.get_by_text(re.compile("future appointment")).first).to_be_visible()
        expect(button(proposer, "Compare records")).to_have_count(0)
        assert_no_browser_storage(proposer)
        snapshots.append(items)
    assert snapshots[0] == snapshots[1]
    api_error(registrar, "list_duplicate_work", {"practice_id": PRACTICE_B}, status=403, code="permission_denied")
    outsider = HttpSession(BASE, SITE)
    outsider.login(OTHER_REGISTRAR, os.environ["REGISTRY_TEST_PASSWORD"])
    api_error(outsider, "list_duplicate_work", scope, status=403, code="permission_denied")
    print("PASS: Duplicate work omitted patient details, two reloads agreed and other practice access was refused")


def verify_queue_scope_change(proposer, manager, work):
    proposer.set_viewport_size({"width": 1440, "height": 5200})
    proposer.reload()
    select_office(proposer)
    first = click_method(proposer, "Duplicate record work", "list_duplicate_work")
    assert len(first["items"]) == 25 and first["next_cursor"]
    restricted = next(row["work_id"] for row in first["items"]
                      if row["past_due"] and row["owner_roster"] == "synthetic-registered-practice-reader")
    label = proposer.get_by_text(f"Work reference {restricted}", exact=True)
    expect(label).to_be_visible()
    run_audit_fixture(manager, "pause-queue-manager")
    try:
        click_method(proposer, "Load more", "list_duplicate_work", conflict="refresh_search")
        expect(label).to_have_count(0)
        expect(button(proposer, "Load more")).to_have_count(0)
        current = click_method(proposer, "Reload work", "list_duplicate_work")
        assert all(row["owner_roster"] == "synthetic-registered-practice-roster" for row in current["items"])
        assert work in {row["work_id"] for row in current["items"]}
        expect(proposer.get_by_text(f"Work reference {work}", exact=True)).to_be_visible()
        expect(label).to_have_count(0)
        assert_no_browser_storage(proposer)
    finally:
        run_audit_fixture(manager, "restore-queue-manager")
    print("PASS: Manager cursor rejected after grant change and reload showed only assigned duplicate work")


def verify_duplicate_retirement_workflow(browser):
    password = os.environ["REGISTRY_TEST_PASSWORD"]
    manager = HttpSession(BASE, SITE)
    manager.login(SYSTEM_MANAGER, password)
    run_audit_fixture(manager, "seed-browser-retirement")
    registrar = HttpSession(BASE, SITE)
    registrar.login(REGISTRAR, password)
    link_signer = HttpSession(BASE, SITE)
    link_signer.login(GUARANTOR_READER, password)
    proposer_context, proposer = open_staff(browser, REGISTRAR)
    reviewer_context, reviewer = open_staff(browser, OFFICE_REGISTRAR)

    def comparison(page, review_id):
        queue = click_method(page, "Duplicate retirement reviews", "list_duplicate_reviews")
        assert any(item["review_id"] == review_id for item in queue["items"])
        row = page.get_by_role("group", name=f"Review {review_id[:8]}", exact=True)
        return click_method(page, "Compare records", "read_review", within=row)

    try:
        proposer.get_by_role("checkbox", name="Patient uses one legal name").click()
        field(proposer, "Legal name", BROWSER_DUPLICATE_NAME)
        field(proposer, "Birth date (YYYY-MM-DD)", SYNTHETIC_DOB)
        match, = click_method(proposer, "Search patients", "search_candidates")["items"]
        assert match["patient_id"] == BROWSER_DUPLICATE_RECORD
        button(proposer, f"{BROWSER_DUPLICATE_NAME} Select patient").click()
        record = click_method(proposer, "Open patient record", "read_patient")
        scope = {"practice_id": record["practice_id"]}
        assert "propose_duplicate_retirement" not in record["staff_actions"]
        expect(button(proposer, "Propose duplicate retirement")).to_have_count(0)
        link = {**scope, "kind": "same_person_link"}
        linked = api_ok(registrar, "open_review", {**link, "proposed_action": {
            "party_ids": [BROWSER_DUPLICATE_RECORD + "-party", BROWSER_STAYING_RECORD + "-party"],
            "source_ref": "synthetic-browser-duplicate-identity-evidence",
        }}, key="synthetic-browser-duplicate-same-person")
        target = {**link, "review_id": linked["review_id"]}
        compared = api_ok(link_signer, "read_review", target)
        api_ok(link_signer, "decide_review", {
            **target, "review_revision": compared["review_revision"], "comparison": compared["comparison"],
            "decision": "approve", "confirmed_evidence": True,
        })
        proposer.get_by_role("button", name=re.compile("^Back")).click()
        linked_record = click_method(proposer, "Open patient record", "read_patient")
        assert "propose_duplicate_retirement" in linked_record["staff_actions"]
        button(proposer, "Propose duplicate retirement").click()
        expect(button(proposer, "Submit retirement review")).to_be_disabled()
        proposer.get_by_role("button", name=re.compile("^Record to keep")).click()
        proposer.get_by_role("menuitem", name=f"{BROWSER_STAYING_NAME} · {BROWSER_STAYING_RECORD}", exact=True).click()
        field(proposer, "Effective date (YYYY-MM-DD)", "2025-06-02")
        hold = click_method(proposer, "Submit retirement review", "open_review", conflict="dependency_unavailable")
        expect(proposer.get_by_text(re.compile(f"Work reference {hold['work_id']}"))).to_be_visible()
        run_audit_fixture(manager, "browser-retirement-evidence")
        opened = click_method(proposer, "Submit retirement review", "open_review")
        assert opened["status"] == "pending" and opened["relationship_work_id"]
        proposer.get_by_role("button", name=re.compile("^Back")).click()
        assert not comparison(proposer, opened["review_id"])["can_decide"]
        expect(button(proposer, "Approve retirement")).to_have_count(0)

        details = comparison(reviewer, opened["review_id"])
        assert details["can_decide"] and details["effective_on"] == "2025-06-02"
        assert details["duplicate"]["patient_id"] == BROWSER_DUPLICATE_RECORD
        assert details["staying"]["patient_id"] == BROWSER_STAYING_RECORD
        expect(reviewer.get_by_text("Record to retire", exact=True)).to_be_visible()
        expect(reviewer.get_by_text("Record to keep", exact=True)).to_be_visible()
        expect(button(reviewer, "Approve retirement")).to_be_disabled()
        reviewer.get_by_role("checkbox", name="I compared the records and confirmed which one stays").click()
        retired = click_method(reviewer, "Approve retirement", "retire_duplicate")
        assert not retired["duplicate_active"] and retired["reason_code"] == "duplicate"
        expect(reviewer.get_by_text("Retirement approved for 2025-06-02.", exact=True)).to_be_visible()
        updated = api_ok(registrar, "read_patient", {**scope, "patient_id": BROWSER_DUPLICATE_RECORD})
        staying = api_ok(registrar, "read_patient", {**scope, "patient_id": BROWSER_STAYING_RECORD})
        assert not updated["active"] and updated["party_id"] == record["party_id"]
        assert staying["active"] and staying["party_id"] == BROWSER_STAYING_RECORD + "-party"
        run_audit_fixture(manager, "inspect-browser-retirement", patient_id=retired["review_id"])
        assert_no_browser_storage(reviewer)
        verify_booked_duplicate_hold(proposer, reviewer, registrar, link_signer, manager, scope, comparison)
    finally:
        proposer_context.close()
        reviewer_context.close()
    print("Registry staff browser passed held duplicate work, same-group comparison and named retirement approval.")



def search_lifecycle_patient(page, name):
    selector = page.get_by_role("checkbox", name="Patient uses one legal name")
    if not selector.is_checked():
        selector.click()
    field(page, "Legal name", name)
    field(page, "Birth date (YYYY-MM-DD)", SYNTHETIC_DOB)
    return click_method(page, "Search patients", "search_candidates")["items"]


def open_lifecycle_record(page, name, patient_id):
    found, = search_lifecycle_patient(page, name)
    assert found["patient_id"] == patient_id
    button(page, f"{name} Select patient").click()
    assert click_method(page, "Open patient record", "read_patient")["patient_id"] == patient_id


def verify_historical_ehr_refusal(page, name, held):
    """PR-12-L175. A prior EHR link blocks deletion but permits authorized deactivation."""
    open_lifecycle_record(page, name, held["patient_id"])
    button(page, "Request hard-delete review").click()
    click_method(page, "Check removal eligibility", "open_review", conflict="linked_activity")
    expect(page.locator("span").and_(page.get_by_text("Linked activity prevents hard deletion.", exact=True))).to_be_visible()
    button(page, "Deactivate patient").click()
    field(page, "Effective date (YYYY-MM-DD)", "2025-02-16")
    page.get_by_role("button", name=re.compile("^Deactivation reason")).click()
    page.get_by_role("menuitem", name="No longer a patient", exact=True).click()
    deactivated = click_method(page, "Confirm deactivation", "deactivate_patient")
    assert deactivated["patient_id"] == held["patient_id"] and not deactivated["active"]
    expect(page.get_by_text("Inactive patient", exact=True)).to_be_visible()
    page.get_by_role("button", name=re.compile("^Back")).click()
    expect(button(page, "Book session")).to_have_count(0)
    print("Registry staff browser passed removal refusal and deactivation with historical chart activity.")
    return deactivated


def verify_inactive_registration(page, registrar, manager, scope, name, held, deactivated):
    """PR-08-L108. The inactive record is visible and a new person needs a recorded reason."""
    original_id = held["patient_id"]
    found, = search_lifecycle_patient(page, name)
    assert found["patient_id"] == original_id and found["active"] is False
    expect(button(page, f"{name} Inactive")).to_be_visible()
    expect(button(page, "Register patient")).to_have_count(0)

    # The API caller needs its own session-bound search proof.
    identity = {"practice_id": scope["practice_id"], "legal_name": {"single": name}, "birth_date": SYNTHETIC_DOB}
    match = api_ok(registrar, "search_candidates", identity)
    command = {**scope, **identity, "registration_mode": "new_party", "administrative_sex": "unknown",
               "match_check": match["match_check"]}
    for reason, suffix in (({}, "missing"), ({"distinct_reason_code": "free_text"}, "invalid")):
        api_error(registrar, "register_patient", {**command, **reason}, status=400, code="invalid_request",
                  key="synthetic-inactive-" + suffix)

    created = register_different_patient(page, original_id)
    assert created["party_id"] != held["party_id"]
    kept = search_lifecycle_patient(page, name)
    assert len(kept) == 2 and {row["patient_id"]: row["active"] for row in kept} == {
        original_id: False, created["patient_id"]: True,
    }
    expect(button(page, f"{name} Select patient")).to_be_visible()
    button(page, f"{name} Inactive").click()
    original = click_method(page, "Open patient record", "read_patient")
    assert original["patient_id"] == original_id and original["party_id"] == held["party_id"]
    assert not original["active"] and original["revision"] == deactivated["revision"]
    assert original["deactivated_on"] == deactivated["effective_on"]
    run_audit_fixture(manager, "inspect-inactive-match:" + original_id, patient_id=created["patient_id"])
    print("PASS: Historical EHR deletion refused, inactive match preserved and separate registration reason verified")
    return created["patient_id"]


def verify_original_reactivation(page, original_id):
    button(page, "Reactivate patient").click()
    field(page, "Effective date (YYYY-MM-DD)", "2025-02-18")
    reactivated = click_method(page, "Confirm reactivation", "reactivate_patient")
    assert reactivated["patient_id"] == original_id
    assert reactivated["active"] and reactivated["effective_on"] == "2025-02-18"
    expect(button(page, "Deactivate patient")).to_be_visible()
    expect(page.get_by_text("Inactive patient", exact=True)).to_have_count(0)
    print("Registry staff browser passed reactivation on the original patient record.")


def verify_patient_lifecycle_workflow(browser):
    password = os.environ["REGISTRY_TEST_PASSWORD"]
    manager = HttpSession(BASE, SITE)
    manager.login(SYSTEM_MANAGER, password)
    registrar = HttpSession(BASE, SITE)
    registrar.login(REGISTRAR, password)
    outsider = HttpSession(BASE, SITE)
    outsider.login(OTHER_REGISTRAR, password)
    scope_row, = [item for item in api_ok(registrar, "staff_contexts", {})["contexts"]
                  if item["practice_label"] == SCOPE_ENTITY and item["office_label"] == SCOPE_OFFICE]
    scope = {key: scope_row[key] for key in ("practice_id", "office_id")}
    api_error(outsider, "list_patient_lifecycle_reviews", scope, status=403, code="permission_denied")

    def register(suffix):
        label = f"{BROWSER_LIFECYCLE_PREFIX} {suffix}"
        identity = {"practice_id": scope["practice_id"], "legal_name": {"single": label}, "birth_date": SYNTHETIC_DOB}
        match = api_ok(registrar, "search_candidates", identity)
        return label, api_ok(registrar, "register_patient", {
            **scope, **identity, "match_check": match["match_check"], "registration_mode": "new_party",
            "administrative_sex": "unknown",
        }, key=f"synthetic-browser-lifecycle-{suffix}")

    held_name, held = register("Historical")
    remove_name, removable = register("Remove")
    _, dependent = register("Dependent")
    run_audit_fixture(manager, "seed-historical-ehr", patient_id=held["patient_id"])
    run_audit_fixture(manager, "seed-clear-lifetime", patient_id=removable["patient_id"])
    api_ok(registrar, "change_patient_fact", fact_request(
        {"practice_id": scope["practice_id"], "patient_id": removable["patient_id"]},
        removable["revision"], "guarantor_assignment", "2025-02-15", values={"relationship": "self"},
    ), key="synthetic-browser-removal-account")

    def reviewed(page, review_id):
        row = page.get_by_role("group", name=f"Review {review_id[:8]}", exact=True)
        return click_method(page, "Review removal", "read_review", within=row)

    def go_back(page):
        page.get_by_role("button", name=re.compile("^Back")).click()

    registrar_context, proposer = open_staff(browser, REGISTRAR)
    reviewer_context, reviewer = open_staff(browser, OFFICE_REGISTRAR)
    try:
        deactivated = verify_historical_ehr_refusal(proposer, held_name, held)
        distinct_id = verify_inactive_registration(proposer, registrar, manager, scope, held_name, held, deactivated)
        verify_original_reactivation(proposer, held["patient_id"])
        go_back(proposer)

        open_lifecycle_record(proposer, remove_name, removable["patient_id"])
        button(proposer, "Request hard-delete review").click()
        request = click_method(proposer, "Check removal eligibility", "open_review")
        assert request["route"] == "independent"
        go_back(proposer)
        proposal_queue = click_method(proposer, "Patient lifecycle reviews", "list_patient_lifecycle_reviews")
        assert any(item["review_id"] == request["review_id"] for item in proposal_queue["items"])
        proposal_view = reviewed(proposer, request["review_id"])
        assert not proposal_view["can_confirm_eligibility"] and proposal_view["removal_scope"] is None
        expect(button(proposer, "Remove patient role")).to_have_count(0)

        review_queue = click_method(reviewer, "Patient lifecycle reviews", "list_patient_lifecycle_reviews")
        assert any(item["review_id"] == request["review_id"] for item in review_queue["items"])
        original = reviewed(reviewer, request["review_id"])
        assert original["can_confirm_eligibility"] and not original["removal_scope"]["retained"]
        expect(reviewer.get_by_text(remove_name, exact=True)).to_be_visible()
        expect(button(reviewer, "Remove patient role")).to_be_disabled()
        confirm = reviewer.get_by_role("checkbox", name="I reviewed the removal and retained records")
        run_audit_fixture(manager, "seed-independent-guarantor:" + dependent["patient_id"],
                          patient_id=removable["patient_id"])
        confirm.click()
        click_method(reviewer, "Remove patient role", "hard_delete_patient", conflict="stale_revision")
        expect(reviewer.locator("span").and_(reviewer.get_by_text("Removal scope changed. Review it again.", exact=True))).to_be_visible()

        refreshed = reviewed(reviewer, request["review_id"])
        assert refreshed["removal_scope"]["retained"]
        expect(reviewer.get_by_text("Guarantor account and contact", exact=True)).to_be_visible()
        expect(button(reviewer, "Remove patient role")).to_be_disabled()
        confirm.click()
        receipt = click_method(reviewer, "Remove patient role", "hard_delete_patient")
        assert receipt["removal_scope"] == refreshed["removal_scope"]
        expect(reviewer.get_by_text("Tombstone reference: " + receipt["tombstone_id"], exact=True)).to_be_visible()
        assert {"patient_role", "patient_audit_values"} <= set(receipt["removal_scope"]["removed"])
        for label in (
            "Removed from live records and audit", "Patient role", "Patient audit values",
            "Retained", "Shared identity", "Used by these roles: guarantor",
            "Guarantor account and contact", "Used by an independent guarantor relationship.",
        ):
            expect(reviewer.get_by_text(label, exact=True)).to_be_visible()
        expect(reviewer.get_by_text("Backup copies age out on the backup retention schedule.", exact=True)).to_be_visible()
        expect(reviewer.get_by_text(remove_name, exact=True)).to_have_count(0)
        api_error(registrar, "read_patient", {"practice_id": scope["practice_id"],
                  "patient_id": removable["patient_id"]}, status=404, code="not_found")
        surviving = api_ok(registrar, "read_patient", {
            "practice_id": scope["practice_id"], "patient_id": dependent["patient_id"],
        })
        assert surviving["guarantor"] == {"party_id": removable["party_id"], "relationship": "parent"}
        run_audit_fixture(manager, "inspect-guarded-removal:" + removable["party_id"],
                          patient_id=removable["patient_id"])
        assert_no_browser_storage(reviewer)
    finally:
        registrar_context.close()
        reviewer_context.close()
    print("Registry staff browser passed dated lifecycle, protected removal refusal, reapproval and scoped receipt.")
    return held["patient_id"], removable["patient_id"], dependent["patient_id"], distinct_id

def save_desk_form(page, action):
    with page.expect_response(
        lambda reply: urlsplit(reply.url).path == "/api/method/frappe.desk.form.save.savedocs",
    ) as pending:
        button(page, action).click()
        if action == "Submit":
            button(page.get_by_role("dialog"), "Yes").click()
    response = pending.value
    assert response.ok, f"The synthetic Desk form could not {action.lower()}."
    return response.json()["docs"][0]


def expect_billing_case_url(page, case_id):
    # Frappe 16 can insert the active workspace between /desk and the DocType.
    # Require the intended document as well as the exact same-origin URL.
    page.wait_for_function(
        """id => window.cur_frm?.doc?.name === id &&
            cur_frm.doc.doctype === 'OpenPractice Billing Case'""",
        arg=case_id,
    )
    shell = page.evaluate("""() => {
        const router = frappe.router;
        return router?.current_shell ? router.shell_slug(router.current_shell) : null;
    }""")
    roots = ["app", "desk"]
    if shell:
        assert "/" not in shell and shell not in {".", ".."}
        roots.append("desk/" + quote(shell, safe=""))
    root = "|".join(re.escape(path) for path in roots)
    case = re.escape(quote(case_id, safe=""))
    expect(page).to_have_url(re.compile(rf"^{re.escape(BASE.rstrip('/'))}/(?:{root})/openpractice-billing-case/{case}$"))


def verify_frozen_claim_desk(page, case_id):
    page.locator('[data-fieldname="place_of_service"] select').select_option("60")
    page.locator('input[data-fieldname="coverage_verified"][data-doctype="OpenPractice Billing Case"]').check()
    saved = save_desk_form(page, "Save")
    assert saved["name"] == case_id and saved["coverage_verified"] == 1 and saved["place_of_service"] == "60"
    approved = save_desk_form(page, "Submit")
    assert approved["name"] == case_id and approved["docstatus"] == 1

    # Seed the new form's child row through Desk's client model. Release still uses the form's Submit action.
    page.evaluate("() => { frappe.new_doc('OpenPractice Claim Batch'); }")
    page.wait_for_function("() => window.cur_frm?.doctype === 'OpenPractice Claim Batch' && cur_frm.is_new()")
    page.evaluate("""caseId => {
        cur_frm.add_child('billing_cases', {billing_case: caseId});
        cur_frm.refresh_field('billing_cases');
    }""", case_id)
    draft = save_desk_form(page, "Save")
    assert draft["billing_cases"][0]["billing_case"] == case_id and draft["docstatus"] == 0
    download = button(page, "Download test 837P")
    import_report = button(page, "Import Novitas acknowledgment")
    expect(download).to_have_count(0)
    released = save_desk_form(page, "Submit")
    assert released["name"] == draft["name"] and released["docstatus"] == 1 and released["claim_count"] == 1
    assert released["phi_snapshot_ref"] and released["portal_result"] == "Awaiting upload"
    expect(import_report).to_have_count(0)

    with page.expect_download() as download_event:
        download.click()
    file = download_event.value
    assert file.suggested_filename == f"{released['name']}-TEST.837"
    payload = file.path().read_bytes()
    file.delete()
    digest = sha256(payload).hexdigest()
    assert digest == released["file_sha256"]
    segments = parse(payload.decode("ascii"))
    assert segments[0][15] == "T"
    assert [row[1] for row in segments if row[0] == "CLM"] == [case_id]
    assert [row[9] for row in segments if row[:2] == ["NM1", "82"]] == ["9000000023"]
    assert b"synthetic-rendering-clinician" not in payload
    assert ["HI", "ABK:Z23"] in segments
    assert any(row[:2] == ["SV1", "HC:G0008"] for row in segments)

    reference = "SYNTHETIC-DESK-TRANSMISSION"
    transmission = page.locator('input[data-fieldname="portal_reference"][data-doctype="OpenPractice Claim Batch"]')
    transmission.fill(reference)
    transmission.press("Tab")
    recorded = save_desk_form(page, "Update")
    assert recorded["portal_reference"] == reference and recorded["upload_file_sha256"] == digest
    assert (recorded["file_ack"], recorded["claim_ack"], recorded["portal_result"]) == (
        "Pending", "Pending", "Awaiting acknowledgments",
    )

    for kind, report, result in (
        ("999", response_999(payload), "Awaiting acknowledgments"),
        ("277CA", response_277(payload, provider_status=False), "Accepted"),
    ):
        with page.expect_response(
            lambda reply: urlsplit(reply.url).path.endswith(".record_novitas_acknowledgment"),
        ) as pending:
            with page.expect_file_chooser() as picker:
                import_report.click()
            picker.value.set_files({
                "name": f"synthetic-{kind}.edi", "mimeType": "application/octet-stream", "buffer": report,
            })
        response = pending.value
        assert response.ok, f"The Desk did not import the synthetic {kind}."
        receipt = response.json()["message"]
        assert (receipt["kind"], receipt["status"], receipt["portal_result"]) == (kind, "Accepted", result)
        assert receipt["report_sha256"] == sha256(report).hexdigest()
        page.wait_for_function("(status) => cur_frm.doc.portal_result === status", arg=result)
        if kind == "999":
            page.wait_for_function("() => cur_frm.doc.file_ack === 'Accepted' && cur_frm.doc.claim_ack === 'Pending'")

    page.reload()
    page.wait_for_function("() => window.cur_frm?.doc?.portal_result === 'Accepted'")
    evidence = page.evaluate("""() => {
        const doc = cur_frm.doc;
        return [doc.name, doc.portal_reference, doc.file_sha256, doc.upload_file_sha256, doc.file_ack, doc.claim_ack];
    }""")
    assert evidence == [released["name"], reference, digest, digest, "Accepted", "Accepted"]
    print("PASS: Desk downloaded the frozen test 837P and retained both matching synthetic acknowledgments after reload")


CLAIM_RESULTS = (
    "/api/method/open_practice.open_practice.doctype.openpractice_claim_batch.openpractice_claim_batch.claim_results"
)


def open_mixed_batch(page, batch, *, reload=False):
    if reload:
        page.reload()
    else:
        page.goto("/app/openpractice-claim-batch/" + quote(batch, safe=""))
    page.wait_for_function("""name => window.cur_frm?.doc?.name === name &&
        cur_frm.doc.doctype === 'OpenPractice Claim Batch' && cur_frm.doc.docstatus === 1""", arg=batch)
    return page.evaluate("""() => {
        const doc = cur_frm.doc;
        return [doc.file_sha256, doc.upload_file_sha256, doc.portal_reference, doc.file_ack, doc.claim_ack,
            doc.portal_result, doc.claim_count];
    }""")


def check_mixed_dialog(page, batch, cases, target):
    with page.expect_response(lambda reply: urlsplit(reply.url).path == CLAIM_RESULTS) as pending:
        button(page, "277CA claim results").click()
    response = pending.value
    assert response.ok and response.request.method == "POST", (
        f"Desk claim read returned HTTP {response.status} ({response.json().get('exc_type')})"
    )
    assert "no-store" in response.headers.get("cache-control", "").lower()
    dialog = page.locator(".modal:visible").filter(has_text="277CA claim results")
    expect(dialog.get_by_text("Accepted 24 · Rejected 1", exact=True)).to_be_visible()
    expect(dialog.get_by_text("Acceptance confirms receipt for processing only. Payment is unconfirmed.")).to_be_visible()
    rows = dialog.locator("section").filter(has=page.get_by_role("button", name=re.compile("^Open billing case ")))
    expect(rows).to_have_count(25)
    for index, case in enumerate(cases):
        item = rows.nth(index)
        expect(item.locator("strong")).to_have_text("Rejected" if case == cases[-1] else "Accepted")
        expect(button(item, "Open billing case " + case)).to_be_visible()
        if case == cases[-1]:
            expect(item.locator("p")).to_have_count(0)
        else:
            number = "000017X" if case == cases[0] else "Unavailable"
            expect(item.locator("p")).to_have_text("Payer claim number · " + number)

    link = button(dialog, "Open billing case " + target)
    link.focus()
    page.keyboard.press("Enter")
    expect_billing_case_url(page, target)
    page.wait_for_function("""([name, batch]) => window.cur_frm?.doc?.name === name &&
        cur_frm.doc.doctype === 'OpenPractice Billing Case' && cur_frm.doc.docstatus === 1 &&
        cur_frm.doc.claim_batch === batch""", arg=[target, batch])
    expect(page.get_by_text("Payer claim number · 000017X", exact=True)).to_have_count(0)


def check_other_practice_batch(browser, batch):
    outsider = staff_context(browser, OTHER_REGISTRAR)
    try:
        path = "/api/resource/OpenPractice%20Claim%20Batch"
        listing = outsider.request.get(path, params={"filters": json.dumps({"name": batch})})
        direct = outsider.request.get(path + "/" + quote(batch, safe=""))
        assert listing.ok
        assert (len(listing.json()["data"]), direct.status) == (0, 403), (
            f"Other practice saw {len(listing.json()['data'])} matching batches and got HTTP {direct.status}"
        )
        assert not direct.json().get("data")
        print("PASS: The other practice could neither list nor read the redacted frozen batch")
    finally:
        outsider.close()


def verify_mixed_claim_desk(browser):
    """Use the 25-case HTTP fixture again with the original roster removed."""
    manager = HttpSession(BASE, SITE)
    manager.login(SYSTEM_MANAGER, os.environ["REGISTRY_TEST_PASSWORD"])
    context = staff_context(browser, REGISTRAR)
    reference = "SYNTHETIC-25-CLAIM-COLORADO"
    try:
        listing = context.request.get("/api/resource/OpenPractice%20Claim%20Batch", params={
            "filters": json.dumps({"portal_reference": reference, "docstatus": 1}),
        })
        assert listing.ok, "The synthetic biller could not list the frozen batch."
        saved, = listing.json()["data"]
        batch = saved["name"]
        check_other_practice_batch(browser, batch)
        page = context.new_page()
        original = open_mixed_batch(page, batch)
        digest, upload, transmission, file_ack, claim_ack, summary, count = original
        assert digest and digest == upload and transmission == reference
        assert (file_ack, claim_ack, summary) == ("Accepted", "Rejected", "Rejected")
        # Submission clears the draft child table. Use the original 837P as the independent case list.
        with page.expect_download() as pending:
            button(page, "Download test 837P").click()
        download = pending.value
        try:
            assert download.suggested_filename == batch + "-TEST.837"
            payload = download.path().read_bytes()
        finally:
            download.delete()
        assert sha256(payload).hexdigest() == digest
        segments = parse(payload.decode("ascii"))
        assert segments[0][15] == "T"
        cases = [row[1] for row in segments if row[0] == "CLM"]
        assert len(cases) == len(set(cases)) == count == 25
        check_mixed_dialog(page, batch, cases, cases[0])
        assert open_mixed_batch(page, batch) == original
        assert open_mixed_batch(page, batch, reload=True) == original
        check_mixed_dialog(page, batch, cases, cases[-1])
        print("PASS: Desk restored 24 accepted claims and one rejection and opened both exact cases by keyboard")
    finally:
        context.close()

    run_audit_fixture(manager, "revoke-browser-billing-evidence")
    try:
        limited = staff_context(browser, REGISTRAR)
        try:
            page = limited.new_page()
            assert open_mixed_batch(page, batch) == original
            assert page.evaluate("() => frappe.session.user") == REGISTRAR
            assert page.evaluate("() => frappe.user.has_role('OpenPractice Test Biller')")
            assert not page.evaluate("() => frappe.user.has_role('OpenPractice Billing Evidence')")
            # The document becomes available before the role-dependent refresh finishes.
            page.wait_for_function("() => cur_frm.fields_dict.portal_reference.df.read_only === true")
            expect(button(page, "277CA claim results")).to_have_count(0)
            expect(page.get_by_text("Payer claim number · 000017X", exact=True)).to_have_count(0)
            denied = limited.request.post(CLAIM_RESULTS, form={"name": batch},
                                          headers={"X-Frappe-CSRF-Token": page.evaluate("() => frappe.csrf_token")})
            assert denied.status == 403 and "no-store" in denied.headers.get("cache-control", "").lower()
            assert denied.json().get("exc_type") == "PermissionError" and not denied.json().get("message")
            assert "000017X" not in denied.text() and all(case not in denied.text() for case in cases)
            print("PASS: Revoking Billing Evidence kept the batch readable and hid and denied the claim results")
        finally:
            limited.close()
    finally:
        run_audit_fixture(manager, "restore-browser-billing-evidence")

    restored = staff_context(browser, REGISTRAR)
    try:
        page = restored.new_page()
        assert open_mixed_batch(page, batch) == original
        expect(button(page, "277CA claim results")).to_be_visible()
        print("PASS: Restoring Billing Evidence returned the Desk results action for the same frozen batch")
    finally:
        restored.close()


def verify_flu_billing_handoff(browser):
    def select_flu_patient(page):
        field(page, "Legal first name", "EXAMPLE")
        field(page, "Legal last name", "ROSTERTEST")
        field(page, "Birth date (YYYY-MM-DD)", "1950-01-01")
        patient, = click_method(page, "Search patients", "search_candidates")["items"]
        click_method(page, "EXAMPLE ROSTERTEST Select patient", "list_sessions")
        return patient

    manager = HttpSession(BASE, SITE)
    manager.login(SYSTEM_MANAGER, os.environ["REGISTRY_TEST_PASSWORD"])
    context, page = open_staff(browser, REGISTRAR, from_home=True)
    try:
        day = "2026-11-22"
        patient = select_flu_patient(page)
        fixture = run_audit_fixture(manager, "configure-browser-flu-billing", patient_id=patient["patient_id"])
        field(page, "Session date (YYYY-MM-DD)", day)
        click_method(page, "Load sessions", "list_sessions")
        field(page, "Start time (HH:MM)", "10:45")
        page.get_by_role("button", name=re.compile("Location")).click()
        page.get_by_role("menuitem", name="Synthetic primary office", exact=True).click()
        page.get_by_role("button", name=re.compile("Visit mode")).click()
        page.get_by_role("menuitem", name="In person", exact=True).click()
        visit = click_method(page, "Book session", "book_session")
        assert visit["patient_id"] == patient["patient_id"] and visit["day"] == day
        assert visit["location_id"] == fixture["clinic_id"]
        assert visit["provider_id"] == "synthetic-rendering-clinician"
        expect(button(page, "Prepare flu test claim")).to_have_count(0)
        for label, stage in STAGES:
            current = click_method(page, label, "advance_session")
            assert current["appointment_id"] == visit["appointment_id"] and current["stage"] == stage
        button(page, "Wrap up session").click()
        wrapped = click_method(page, "Confirm and wrap up", "advance_session")
        assert wrapped["appointment_id"] == visit["appointment_id"] and wrapped["ready_for_billing"]
        case_id = click_method(page, "Prepare flu test claim", "prepare_mock_billing")["billing_case_id"]
        expect(button(page, "Review billing case")).to_be_visible()

        page.reload()
        select_office(page)
        assert select_flu_patient(page)["patient_id"] == patient["patient_id"]
        field(page, "Session date (YYYY-MM-DD)", day)
        listed = click_method(page, "Load sessions", "list_sessions")["sessions"]
        assert [row["billing_case_id"] for row in listed if row["appointment_id"] == visit["appointment_id"]] == [case_id]
        expect(button(page, "Prepare flu test claim")).to_have_count(0)
        assert_no_browser_storage(page)

        with page.expect_response(lambda reply: urlsplit(reply.url).path == "/api/method/frappe.desk.form.load.getdoc") as pending:
            button(page, "Review billing case").click()
        expect_billing_case_url(page, case_id)
        response = pending.value
        assert response.ok, "The billing case could not load in the authenticated Desk session."
        case, = [doc for doc in response.json()["docs"] if doc.get("name") == case_id]
        assert (case["source_appointment"], case["service_date"], case["docstatus"]) == (visit["appointment_id"], day, 0)
        assert case["diagnosis_count"] == 1 and case["charges"][0]["procedure_code"] == "G0008"
        assert not case.get("coverage_verified") and not case.get("place_of_service")
        print("Registry staff browser reopened the same wrapped-session flu billing draft in Desk after reload.")
        verify_frozen_claim_desk(page, case_id)
    finally:
        context.close()


def main():
    with sync_playwright() as playwright:
        browser = DiagnosticBrowser(playwright.chromium.launch())
        context, page = open_staff(browser, REGISTRAR, from_home=True)
        registry_requests = []
        page.on("request", lambda request: registry_requests.append(request) if PREFIX in request.url else None)
        expect(page.get_by_role("heading", name="Find a patient")).to_be_visible(timeout=30_000)
        manage = "Manage assisted living facilities"
        facility_label = "Synthetic Browser ALF"
        click_method(page, manage, "list_alf_locations")
        for label, value in (("Facility name", facility_label), ("Facility address", "1 Synthetic Browser Avenue")):
            editor = page.get_by_role("textbox", name=label, exact=True)
            editor.click()
            expect(editor).to_be_focused()
            # Flutter can replace the editable node while attaching keyboard input.
            editor.evaluate("() => new Promise(done => requestAnimationFrame(() => requestAnimationFrame(done)))")
            editor.press("Home")
            editor.press_sequentially(value, delay=25)
            expect(editor).to_have_value(value)
            editor.press("Tab")
        facility = click_method(page, "Register ALF", "register_alf_location")
        assert facility["contract_status"] == "unknown"
        button(page, "Edit agreement for " + facility_label).click()
        page.get_by_role("button", name=re.compile("Practice agreement")).click()
        page.get_by_role("menuitem", name="Agreement in place", exact=True).click()
        revised = click_method(page, "Save agreement", "set_alf_agreement")
        assert revised["location_id"] == facility["location_id"] and revised["contract_status"] == "contracted"
        button(page, "Back").click()
        assert search(page)["items"] == []
        expect(page.get_by_text("No exact match.")).to_be_visible()
        patient = click_method(page, "Register patient", "register_patient")
        expect(page.get_by_role("heading", name="Selected patient")).to_be_visible()
        page.get_by_role("button", name=re.compile("Location")).click()
        page.get_by_role("menuitem", name=facility_label, exact=True).click()
        page.get_by_role("button", name=re.compile("Visit mode")).click()
        page.get_by_role("menuitem", name="Telemedicine", exact=True).click()
        appointment = click_method(page, "Book session", "book_session")
        assert appointment["patient_id"] == patient["patient_id"]
        assert appointment["provider_id"] == "synthetic-rendering-clinician"
        assert appointment["location_id"] == facility["location_id"]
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
        select_office(page)
        facilities = click_method(page, manage, "list_alf_locations")["locations"]
        assert revised in facilities
        expect(page.get_by_role(
            "group", name=f"{facility_label} 1 Synthetic Browser Avenue · Agreement in place", exact=True,
        )).to_be_visible()
        button(page, "Back").click()
        matches = search(page)
        assert [row["patient_id"] for row in matches["items"]] == [patient["patient_id"]]
        sessions = click_method(
            page, f"{BROWSER_PATIENT_NAME} Select patient", "list_sessions"
        )["sessions"]
        assert [
            row["appointment_id"] for row in sessions if row["ready_for_billing"]
            and row["patient_id"] == patient["patient_id"]
        ] == [appointment["appointment_id"]]
        saved, = [row for row in sessions if row["appointment_id"] == appointment["appointment_id"]]
        assert saved["provider_id"] == appointment["provider_id"]
        expect(page.get_by_text(re.compile("^Ready for billing"))).to_be_visible()
        # Match visit details, excluding the provider selector's default value.
        details = re.compile(r"telemedicine[\s\S]*Synthetic Visit Clinician")
        expect(page.get_by_text(details).or_(page.get_by_label(details)).first).to_be_visible()
        print("Registry staff browser registered an ALF, retained its agreement after reload, and booked it.")
        page.get_by_role("button", name=re.compile("Location")).click()
        page.get_by_role("menuitem", name="Synthetic primary office", exact=True).click()
        page.get_by_role("button", name=re.compile("Visit mode")).click()
        page.get_by_role("menuitem", name="In person", exact=True).click()
        clinic = click_method(page, "Book session", "book_session")
        assert clinic["patient_id"] == patient["patient_id"] and clinic["stage"] == "scheduled"
        assert clinic["location_kind"] == "clinic" and clinic["mode"] == "in-person"
        assert clinic["location_id"] != appointment["location_id"]
        assert clinic["provider_id"] == appointment["provider_id"]
        print("Registry staff browser booked the completed setup's primary clinic.")
        verify_record_editing(page, patient["patient_id"])
        verify_coverage_editing(page, patient["patient_id"])
        parent_party = verify_guarantor_assignment(page, patient["patient_id"])
        assert_no_browser_storage(page)
        assert all(request.method == "POST" and not urlsplit(request.url).query for request in registry_requests)
        context.close()

        context, page = open_staff(browser, OFFICE_REGISTRAR, from_home=True)
        matches = search(page)
        assert [row["patient_id"] for row in matches["items"]] == [patient["patient_id"]]
        button(page, f"{BROWSER_PATIENT_NAME} Select patient").click()
        read_only = click_method(page, "Open patient record", "read_patient")
        assert set(read_only["staff_actions"]) == {
            "verify_subscriber", "verify_guarantor_assignment", "propose_hard_delete",
        }
        expect(button(page, "Deactivate patient")).to_have_count(0)
        assert "coverage_payers" not in read_only
        assert list(read_only["coverage_payer_names"].values()) == ["Synthetic Denver Payer"]
        expect(page.get_by_text(BROWSER_PATIENT_REVISED_EMAIL, exact=True)).to_be_visible()
        expect(page.get_by_text(f"Member ID: {BROWSER_PATIENT_MEMBER_ID}", exact=True)).to_be_visible()
        expect(button(page, "Revise coverage")).to_have_count(0)
        expect(button(page, "Edit demographics")).to_have_count(0)
        expect(button(page, "Revise email")).to_have_count(0)
        expect(button(page, "Register a different patient")).to_have_count(0)
        context.close()

        verify_patient_communication(browser, patient["patient_id"])
        verify_coverage_review_office(browser)
        verify_owner_workspace(browser)
        verify_existing_guarantor_assignment(browser, patient["patient_id"], parent_party)
        verify_nonself_coverage(browser, patient["patient_id"])
        verify_distinct_registration(browser, patient["patient_id"])
        verify_guarantor_contact_review(browser)
        verify_guarantor_registration(browser)
        verify_staff_identity_group(browser)
        verify_identity_review_workflow(browser)
        verify_duplicate_retirement_workflow(browser)
        lifecycle_ids = verify_patient_lifecycle_workflow(browser)
        verify_flu_billing_handoff(browser)
        verify_mixed_claim_desk(browser)

        context, page = open_staff(browser, SETUP_ONLY)
        expect(page.get_by_text("No patient registry access is assigned to this account.")).to_be_visible(timeout=30_000)
        expect(button(page, "Search patients")).to_have_count(0)
        assert_no_browser_storage(page)
        context.close()
        diagnostic_ids = (patient["patient_id"], *lifecycle_ids)
        require_browser_patient_ids(diagnostic_ids)
        # The Python test driver uses the disposable manager. No inventory is sent to Chromium.
        manager = HttpSession(BASE, SITE)
        manager.login(SYSTEM_MANAGER, os.environ["REGISTRY_TEST_PASSWORD"])
        inventory = run_audit_fixture(manager, "diagnostic-accounts", patient_id=diagnostic_ids[0])
        browser.check(diagnostic_ids, account_digests=inventory.get("digests"))
        print("PASS: Chromium console and page errors omit synthetic patient data")
        if diagnostic_file := os.environ.get("REGISTRY_DIAGNOSTIC_PATIENT_FILE"):
            Path(diagnostic_file).write_text("\n".join(diagnostic_ids), encoding="ascii")
        print("Registry staff browser passed registration, ALF telemedicine booking, wrap-up, reload, contact and coverage edits, overlap refusal, dated history, distinct registration, and staff access boundaries.")


if __name__ == "__main__":
    main()
