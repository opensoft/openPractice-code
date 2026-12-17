"""Browser and native openHR readback for three synthetic practice setups."""

import json
import os
import re
from urllib.parse import quote

from playwright.sync_api import expect, sync_playwright


PRACTICE = os.environ["PRACTICELAB_URL"].rstrip("/")
OPENHR = os.environ.get("PRACTICELAB_OPENHR_TEST_URL", "http://127.0.0.1:8010").rstrip("/")
API = "/api/method/open_practice.frappe_practice_onboarding."
COMPANY = "/api/resource/Company"
REQUEST_FIELD = "custom_openpractice_request_id"
# Synthetic 90000000x provider fixtures. See tests/registry/fixture-provenance.md.
MOCK_REGISTRY_NPI = "9000000015"
SYNTHETIC_NPI = "S1992677330"
SYNTHETIC_PRACTICE = "Synthetic Brett PracticeLab T13 LLC"
REGISTRY_DETAILS = {
    "office_name": "Synthetic Solo Office",
    "legal_entity_name": "Synthetic Solo LLC",
    "office_address": "1 Synthetic Avenue\nDenver, CO 80202",
}


def company_record(api, identifier):
    response = api.get(OPENHR + COMPANY + "/" + quote(identifier, safe=""))
    assert response.ok, f"Company readback HTTP {response.status}"
    return response.json()["data"]


def assert_one_request(api, company):
    assert company[REQUEST_FIELD]
    response = api.get(OPENHR + COMPANY, params={
        "filters": json.dumps([[REQUEST_FIELD, "=", company[REQUEST_FIELD]]]),
        "fields": json.dumps(["name"]),
    })
    assert response.ok, f"Request-key readback HTTP {response.status}"
    assert response.json()["data"] == [{"name": company["name"]}]


def sign_in(browser, alias):
    page = browser.new_page()
    page.goto(PRACTICE + "/new-practice")
    expect(page).to_have_url(re.compile("/login"))
    page.locator("#login_email").fill(f"onboarding-{alias}@example.org")
    page.locator("#login_password").fill(os.environ["PRACTICELAB_SMOKE_PASSWORD"])
    page.locator(".btn-login").click()
    expect(page).to_have_url(re.compile("/new-practice$"), timeout=15_000)
    return page


def save_practice(page, office, company, practice_type):
    page.get_by_label("Office name").fill(office)
    page.get_by_label("Office address").fill("1 Synthetic Avenue, Denver, CO")
    page.get_by_label("Legal entity name").fill(company)
    page.get_by_label("Practice type").select_option(practice_type)
    page.get_by_role("button", name="Save practice").click()
    expect(page.get_by_role("status")).to_have_text("Practice saved")
    page.reload()
    expect(page.get_by_label("Practice type")).to_have_value(practice_type)
    expect(page.get_by_label("Office name")).to_have_value(office)


def verify_npi_lookup(page):
    def lookup(route):
        assert route.request.post_data_json == {"npi": MOCK_REGISTRY_NPI}
        route.fulfill(json={"message": {"match": "organization", "fields": REGISTRY_DETAILS}})

    def search(route):
        assert route.request.post_data_json == {
            "practice_name": "Synthetic Solo", "city": "Denver", "region": "CO", "postal_code": "",
        }
        route.fulfill(json={"message": {"matches": [
            {"npi": MOCK_REGISTRY_NPI, "fields": REGISTRY_DETAILS},
        ], "limited": False}})

    page.route("**" + API + "lookup_npi", lookup)
    page.route("**" + API + "search_npis", search)
    npi = page.get_by_label("Organization NPI")
    office = page.get_by_label("Office name")
    address = page.get_by_label("Office address")
    expect(page.locator("#setup input").first).to_have_attribute("name", "npi")
    npi.fill(MOCK_REGISTRY_NPI)
    expect(office).to_have_value(REGISTRY_DETAILS["office_name"])
    expect(address).to_have_value(REGISTRY_DETAILS["office_address"])

    office.fill("Reviewed office name")
    npi.clear()
    expect(office).to_have_value("Reviewed office name")
    expect(address).to_have_value("")

    page.get_by_text("Find NPI by name and location", exact=True).click()
    page.get_by_label("Practice name", exact=True).fill("Synthetic Solo")
    page.get_by_label("City", exact=True).fill("Denver")
    page.get_by_label("State", exact=True).fill("CO")
    page.get_by_label("State", exact=True).press("Enter")
    page.get_by_role("button", name=re.compile("NPI " + MOCK_REGISTRY_NPI)).click()
    expect(npi).to_have_value(MOCK_REGISTRY_NPI)
    expect(office).to_have_value("Reviewed office name")
    page.get_by_role("button", name="Use registry details").click()
    expect(office).to_have_value(REGISTRY_DETAILS["office_name"])
    expect(address).to_have_value(REGISTRY_DETAILS["office_address"])
    page.unroute("**" + API + "lookup_npi", lookup)
    page.unroute("**" + API + "search_npis", search)


def verify_synthetic_npi(page):
    npi = page.get_by_label("Organization NPI")
    legal_entity = page.get_by_label("Legal entity name")
    status = page.locator("#practice-npi-status")

    npi.fill("S1992677331")
    expect(status).to_have_text("No synthetic practice found for this identifier.")

    npi.fill(SYNTHETIC_NPI)
    expect(status).to_contain_text(f"QA fixture found {SYNTHETIC_PRACTICE}.")
    expect(legal_entity).to_have_value(SYNTHETIC_PRACTICE)
    save_practice(page, "Synthetic Denver QA Office", SYNTHETIC_PRACTICE, "Group")
    expect(npi).to_have_value(SYNTHETIC_NPI)
    response = page.request.get(PRACTICE + API + "get_setup")
    assert response.ok, response.status
    record = response.json()["message"]
    assert record["npi"] == SYNTHETIC_NPI
    assert record["legal_entity_name"] == SYNTHETIC_PRACTICE

    # Clear the draft fields before continuing with the existing registry and Company tests.
    npi.clear()
    page.get_by_label("Office name").clear()
    page.get_by_label("Office address").clear()
    legal_entity.clear()


def confirm_existing_company(page, identifier):
    action = page.get_by_label("Company action")
    action.select_option("Link existing Company")
    company = page.get_by_label("Existing Company ID")
    confirm = page.get_by_label(re.compile("I confirm"))
    company.fill("Synthetic alternative")
    confirm.check()
    company.fill(identifier)
    expect(confirm).not_to_be_checked()
    confirm.check()
    action.select_option("Create Company")
    action.select_option("Link existing Company")
    expect(confirm).not_to_be_checked()

    entity = page.get_by_label("Legal entity name")
    saved = entity.input_value()
    confirm.check()
    entity.fill("Synthetic unsaved entity")
    expect(confirm).not_to_be_checked()
    confirm.check()
    page.get_by_role("button", name="Connect Company").click()
    expect(page.locator("#notice")).to_contain_text("Restore the saved legal entity name")
    expect(confirm).not_to_be_checked()
    entity.fill(saved)
    confirm.check()


def verify_failed_link_needs_confirmation(page):
    pending = []
    page.route("**" + API + "connect_company", lambda route: pending.append(route), times=1)
    confirm = page.get_by_label(re.compile("I confirm"))
    with page.expect_request("**" + API + "connect_company"):
        page.get_by_role("button", name="Connect Company").click()
    expect(confirm).to_be_disabled()
    request, = pending
    assert request.request.post_data_json["legal_entity_name"] == "Synthetic Group LLC"
    request.fulfill(status=503, json={})
    expect(page.locator("#notice")).to_contain_text("Try again")
    expect(confirm).to_be_enabled()
    expect(confirm).not_to_be_checked()
    confirm.check()


def expect_connected(page, company):
    expect(page.get_by_role("status")).to_have_text("Company connected", timeout=20_000)
    expect(page.locator("#company")).to_contain_text(company)
    page.reload()
    expect(page.get_by_role("status")).to_have_text("Company connected")
    expect(page.locator("#company")).to_contain_text(company)


def main():
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        token = os.environ["PRACTICELAB_COMPANY_KEY"] + ":" + os.environ["PRACTICELAB_COMPANY_SECRET"]
        headers = {"Authorization": "token " + token}
        if site_name := os.environ.get("PRACTICELAB_OPENHR_TEST_SITE_NAME"):
            headers["X-Frappe-Site-Name"] = site_name
        native = playwright.request.new_context(extra_http_headers=headers)
        anonymous = playwright.request.new_context()
        denied = anonymous.get(PRACTICE + API + "get_setup")
        assert denied.status in (401, 403), denied.status
        for method, values in (("lookup_npi", {"npi": SYNTHETIC_NPI}), ("search_npis", {"city": "Denver"})):
            denied = anonymous.post(PRACTICE + API + method, data=values)
            assert denied.status in (401, 403), denied.status

        solo = sign_in(browser, "solo")
        verify_synthetic_npi(solo)
        verify_npi_lookup(solo)
        save_practice(solo, "Synthetic Solo Office", "Synthetic Solo LLC", "Single practitioner")
        expect(solo.get_by_label("Organization NPI")).to_have_value(MOCK_REGISTRY_NPI)
        solo.get_by_role("button", name="Connect Company").click()
        expect_connected(solo, "Synthetic Solo LLC")
        assert_one_request(native, company_record(native, "Synthetic Solo LLC"))
        solo.close()

        group = sign_in(browser, "group")
        save_practice(group, "Synthetic Group Office", "Synthetic Group LLC", "Group")
        expect(group.get_by_label("Organization NPI")).to_have_value("")
        existing = company_record(native, "Synthetic Group LLC")
        confirm_existing_company(group, existing["name"])
        verify_failed_link_needs_confirmation(group)
        group.get_by_role("button", name="Connect Company").click()
        expect_connected(group, existing["name"])
        assert company_record(native, existing["name"]) == existing
        group.close()

        lost = sign_in(browser, "lost")
        save_practice(lost, "Synthetic Retry Office", "Synthetic Lost Response LLC", "Single practitioner")
        lost.get_by_role("button", name="Connect Company").click()
        expect(lost.get_by_role("status")).to_have_text("Connection unresolved", timeout=20_000)
        original = company_record(native, "Synthetic Lost Response LLC")
        assert_one_request(native, original)
        lost.reload()
        legal_entity = lost.get_by_label("Legal entity name")
        expect(legal_entity).to_have_value("Synthetic Lost Response LLC")
        legal_entity.fill("Synthetic unsaved entity")
        retry = lost.get_by_role("button", name="Retry connection")
        retry.click()
        expect(lost.locator("#notice")).to_contain_text("Restore the saved legal entity name")
        legal_entity.fill("Synthetic Lost Response LLC")
        retry.click()
        expect_connected(lost, original["name"])
        assert company_record(native, original["name"]) == original
        assert_one_request(native, original)
        browser.close()
        print("Passed solo Company create, group Company link without modification, and retry after a dropped create response.")


if __name__ == "__main__":
    main()
