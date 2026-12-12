"""Flutter comparison and Python link contract, intercepted locally in Chromium."""

import os
from pathlib import Path
import re
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit
from unittest.mock import patch

from playwright.sync_api import expect, sync_playwright

from ehr_link_fixture import LinkTrial
from ehr_publication_fixture import PublicationChart, PublicationTrial
from open_practice.registry.transport import ApiFault, request_payload

ORIGIN = "http://127.0.0.1:18198"
ROOT = "/assets/open_practice/registry_staff/"
API = "/api/method/open_practice.registry.api.v1."
BUILD = Path("apps/registry_staff/build/ehr-link-preview").resolve()
TYPES = {".html": "text/html", ".js": "text/javascript", ".wasm": "application/wasm", ".json": "application/json"}


def intercept(route, trial):
    request = route.request
    if not request.url.startswith(ORIGIN + "/"):
        return route.abort()
    path = urlsplit(request.url).path
    if path.startswith(ROOT):
        asset = (BUILD / (path.removeprefix(ROOT) or "index.html")).resolve()
        if asset.is_relative_to(BUILD) and asset.is_file():
            return route.fulfill(body=asset.read_bytes(), content_type=TYPES.get(asset.suffix, "application/octet-stream"))
    if not path.startswith(API):
        return route.abort()
    assert request.method == "POST" and request.headers.get("x-frappe-csrf-token") == "synthetic-only"
    body = request_payload(request.post_data_json, request.headers["content-type"].split(";")[0])
    if path == API + "read_patient":
        assert body["practice_id"] == "practice" and body["patient_id"] == "patient-1"
        patient, _ = trial.patient("practice", "patient-1")
        result = {k: patient[k] for k in ("patient_id", "revision", "legal_name", "birth_date",
                                         "administrative_sex", "active")}
        result.update(contacts={}, coverages=[], staff_actions=[], facts_as_of=trial.day,
                      ehr_delivery_alerts=trial.publisher().patient_alerts("patient-1"))
        return route.fulfill(json={"message": {"status": "ok", "result": result}},
                             headers={"Cache-Control": "no-store"})
    service = trial.service()
    handle = {"preview_ehr_link": service.preview, "confirm_ehr_link": service.confirm}[path.removeprefix(API)]
    try:
        message = {"status": "ok", "result": handle(body)}
        status = 200
    except ApiFault as exc:
        message, status = {"status": "error", "code": exc.code}, exc.status
    return route.fulfill(status=status, json={"message": message}, headers={"Cache-Control": "no-store"})


def exercise(browser, trial, width):
    errors = []
    page = browser.new_page(viewport={"width": width, "height": 820}, service_workers="block")
    page.set_default_timeout(8000)
    page.on("pageerror", lambda exc: errors.append(str(exc)))
    page.route("**/*", lambda route: intercept(route, trial))
    page.goto(ORIGIN + ROOT)

    def button(label):
        return page.get_by_role("button", name=label, exact=True)

    def compare():
        target = page.get_by_role("textbox", name="openChart patient ID", exact=True)
        target.click()
        expect(target).to_have_attribute("form", re.compile(".+"))
        target.fill("OC-1")
        expect(target).to_have_value("OC-1")
        button("Compare records").click()
        expect(button("Confirm link")).to_be_disabled()
        for field in ("Ana María Example", "1990-04-07", "female"):
            values = page.get_by_text(field, exact=True)
            expect(values).to_have_count(2)
            left, right = (values.nth(i).bounding_box() for i in (0, 1))
            assert left["x"] < right["x"] and abs(left["y"] - right["y"]) <= 1
        assert not trial.chart.requests and not trial.links.rows()

    def sign():
        page.get_by_role("checkbox").click()
        button("Confirm link").click()

    compare()
    button("Cancel").click()
    compare()
    trial.patients["patient-1"]["revision"] = "revision-b"
    sign()
    expect(page.locator("flt-semantics").get_by_text("The comparison is no longer available.", exact=False)).to_be_visible()
    compare()
    sign()
    expect(page.get_by_text("Patient linked", exact=True)).to_be_visible()
    expect(page.get_by_text("Ana María Example", exact=True)).to_have_count(0)
    trial.reopen()
    row, = trial.links.rows()
    assert len(trial.chart.requests) == 1 and row["actor"] == trial.grant.roster_id
    assert trial.links.active(row["link_id"]) == trial.chart.links[row["link_id"]]
    assert not errors
    page.close()
    print(width, "side by side, cancel, stale comparison, one signed link, durable readback passed")


def exercise_delivery(browser, trial, width):
    second = PublicationChart("chart-second", trial.schema)
    third = PublicationChart("chart-third", trial.schema)
    trial.link(trial.chart)
    second.revoke(trial.link(second))
    trial.link(third)
    trial.edit({"birth_date": "1990-04-08"})
    one, two, three = trial.links.queue()
    assert trial.publisher().deliver(one["message_id"]) == "identity_review"
    assert trial.publisher(second).deliver(two["message_id"]) == "rejected"
    with patch.object(third, "publish", side_effect=TimeoutError()):
        outcomes = [trial.publisher(third).deliver(three["message_id"]) for _ in range(3)]
        assert outcomes == ["pending", "pending", "work"]
    trial.reopen()
    errors = []
    page = browser.new_page(viewport={"width": width, "height": 950}, service_workers="block")
    page.set_default_timeout(8000)
    page.on("pageerror", lambda exc: errors.append(str(exc)))
    page.route("**/*", lambda route: intercept(route, trial))
    page.goto(ORIGIN + ROOT + "?scenario=delivery")
    for attempt in range(2):
        if attempt:
            page.reload()
        for title in ("Identity review required", "EHR rejected an update", "EHR delivery needs follow-up"):
            expect(page.get_by_text(title, exact=False).first).to_be_visible()
        expect(page.get_by_text("never-send", exact=False)).to_have_count(0)
    assert not errors
    page.close()
    print(width, "held, rejected and exhausted delivery alerts on patient record survived reload")


if __name__ == "__main__":
    if not __debug__ or not (BUILD / "main.dart.js").is_file():
        raise SystemExit("Build the synthetic preview and run with assertions enabled.")
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True)
        for size in (360, 1100):
            with TemporaryDirectory() as temp:
                fixture = LinkTrial(Path(temp), os.environ["RATIFIED_PATIENT_LINK_SCHEMA"])
                try:
                    exercise(browser, fixture, size)
                finally:
                    fixture.close()
            with TemporaryDirectory() as temp:
                delivery = PublicationTrial(Path(temp), os.environ["RATIFIED_PATIENT_LINK_SCHEMA"])
                try:
                    with delivery.registry():
                        exercise_delivery(browser, delivery, size)
                finally:
                    delivery.close()
        browser.close()
