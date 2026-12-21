"""Flutter comparison and Python link contract, intercepted locally in Chromium."""

import os
from pathlib import Path
import re
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit
from unittest.mock import patch

from playwright.sync_api import expect, sync_playwright

from ehr_journal_fixture import journal_site
from open_practice.registry.ehr_link_store import SiteLinkJournal
from ehr_link_fixture import LinkTrial, synthetic_legal_name
from ehr_correction_fixture import CorrectionTrial
from ehr_publication_fixture import PublicationChart, PublicationTrial
from open_practice.ehr_contract import EhrRefusal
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
        patient, version = trial.patient("practice", "patient-1")
        result = {k: patient[k] for k in ("patient_id", "revision", "legal_name", "birth_date",
                                         "administrative_sex", "active")}
        actions = ["ehr_reassert"] if {"patient.ehr.review", "patient.update"} <= trial.grant.capabilities else []
        result.update(contacts={}, coverages=[], staff_actions=actions, facts_as_of=trial.day,
                      ehr_delivery_alerts=trial.publisher().patient_alerts("patient-1", expected_version=version))
        if isinstance(trial, CorrectionTrial):
            result["ehr_corrections"] = trial.corrections().work("patient-1", expected_version=version)
            actions.append("ehr_correction")
        return route.fulfill(json={"message": {"status": "ok", "result": result}},
                             headers={"Cache-Control": "no-store"})
    service = trial.service()
    if path == API + "decide_ehr_correction":
        assert set(body) <= {"patient_id", "practice_id", "work_id", "comparison", "outcome", "decline_reason"}
        handle = trial.corrections().decide
    elif path == API + "reassert_ehr_birth_date":
        handle = trial.publisher().reviews.reassert
    else:
        handle = {
            "preview_ehr_link": service.preview,
            "confirm_ehr_link": service.confirm,
            "reconcile_ehr_link": service.reconcile,
            "compare_pending_ehr_link": service.compare_pending,
            "compare_recovered_ehr_link": service.compare_recovered,
            "confirm_recovered_ehr_link": service.confirm_recovered,
        }[path.removeprefix(API)]
    try:
        message = {"status": "ok", "result": handle(body)}
        status = 200
    except ApiFault as exc:
        message, status = {"status": "error", "code": exc.code}, exc.status
    except (TimeoutError, EhrRefusal) as exc:
        if isinstance(exc, EhrRefusal) and exc.code != "version_content_conflict":
            raise
        message, status = {"status": "error", "code": "outcome_indeterminate"}, 409
    return route.fulfill(status=status, json={"message": message}, headers={"Cache-Control": "no-store"})


def select_chart_patient(page, *, retained=False):
    target = page.get_by_role("textbox", name="openChart patient ID", exact=True)
    target.click()
    expect(target).to_be_focused()
    # Flutter can replace the focused input as it attaches the editing keyboard.
    page.evaluate("() => new Promise(done => requestAnimationFrame(() => requestAnimationFrame(done)))")
    expect(target).to_be_focused()
    expect(target).to_have_attribute("autocomplete", "off")
    if not retained:
        expect(target).to_have_value("")
        target.press_sequentially("OC-1", delay=75)
    expect(target).to_have_value("OC-1")


def exercise(browser, trial, width):
    errors = []
    page = browser.new_page(viewport={"width": width, "height": 820}, service_workers="block")
    page.set_default_timeout(8000)
    page.on("pageerror", lambda exc: errors.append(str(exc)))
    page.route("**/*", lambda route: intercept(route, trial))
    page.goto(ORIGIN + ROOT)

    def button(label):
        return page.get_by_role("button", name=label, exact=True)

    original = "Synthetic-Ana Synthetic-María Synthetic-Example"

    def compare(*, retained=False, held=False, requests=0):
        select_chart_patient(page, retained=retained)
        button("Compare records").click()
        expect(page.locator('flt-text-editing-host form [autocomplete="on"]')).to_have_count(0)
        if held:
            expect(pending).to_be_visible()
            expect(button("Confirm link")).to_have_count(0)
            expect(page.get_by_text(original, exact=True)).to_have_count(0)
            return
        expect(button("Confirm link")).to_be_disabled()
        for field in (original, "1990-04-07", "female"):
            values = page.get_by_text(field, exact=True)
            expect(values).to_have_count(2)
            left, right = (values.nth(i).bounding_box() for i in (0, 1))
            assert left["x"] < right["x"] and abs(left["y"] - right["y"]) <= 1
        assert len(trial.chart.requests) == requests and not trial.links.rows()

    def sign():
        page.get_by_role("checkbox").click()
        button("Confirm link").click()

    compare()
    button("Cancel").click()
    compare(retained=True)
    trial.patients["patient-1"]["revision"] = "revision-b"
    sign()
    # Confirmation may already have reached the chart. Check the journal
    # before offering either a new comparison or a create request.
    expect(page.locator("flt-semantics").get_by_text("The records changed. Check the latest request", exact=False)).to_be_visible()
    expect(button("Compare records")).to_have_count(0)
    expect(button("Create a new openChart patient")).to_have_count(0)
    expect(button("Confirm link")).to_have_count(0)
    assert not trial.chart.requests and not trial.links.rows()
    with page.expect_response(lambda response: response.url == ORIGIN + API + "reconcile_ehr_link") as checked:
        button("Check latest request").click()
    assert checked.value.status == 200
    assert checked.value.json()["message"]["result"] == {"status": "no_request"}
    expect(page.locator("flt-semantics").get_by_text("No saved request was found.", exact=False)).to_be_visible()
    assert not trial.chart.requests and not trial.links.rows()
    compare()
    pending = page.locator("flt-semantics").get_by_text("The result is pending verification.", exact=False)
    exchange = trial.chart.exchange

    def lose_reply(message, **kwargs):
        exchange(message, **kwargs)
        raise TimeoutError()

    with patch.object(trial.chart, "exchange", lose_reply):
        sign()
        expect(pending).to_be_visible()
    trial.reopen()
    page.reload()
    with patch.dict(trial.chart.patients["OC-1"], revision="rev-2"):
        compare(held=True)
    assert len(trial.chart.requests) == 1 and not trial.links.rows()
    page.reload()
    compare(requests=1)
    sign()
    expect(page.get_by_text("Patient linked", exact=True)).to_be_visible()
    expect(page.get_by_text(original, exact=True)).to_have_count(0)
    trial.reopen()
    row, = trial.links.rows()
    assert len(trial.chart.requests) == 1 and row["actor"] == trial.grant.roster_id
    assert trial.links.active(row["link_id"]) == trial.chart.links[row["link_id"]]
    assert not errors
    page.close()
    print(width, "side by side, cancel, stale comparison, lost reply, changed chart held, one signed link, durable readback passed")


def exercise_recovery(browser, fixture, width, *, create):
    """Interrupt delivery before and after acceptance, then recheck the original decision."""
    trial, db, key, _ = fixture
    chart = trial.chart
    original_exchange = chart.exchange
    page = browser.new_page(viewport={"width": width, "height": 820}, service_workers="block")
    page.set_default_timeout(10000)
    errors = []
    page.on("pageerror", lambda exc: errors.append(str(exc)))
    page.route("**/*", lambda route: intercept(route, trial))
    page.goto(ORIGIN + ROOT)

    def button(label):
        return page.get_by_role("button", name=label, exact=True)

    def lose_reply(message, **kwargs):
        original_exchange(message, **kwargs)
        raise TimeoutError()

    def reopen():
        trial.links = SiteLinkJournal(chart.route, key=key)
        page.reload()
        button("Check latest request").click()

    def compare_again():
        expect(page.get_by_text("Synthetic-Ana Synthetic-María Synthetic-Corrected", exact=True)).to_be_visible()
        expect(page.get_by_text("Synthetic-Ana Synthetic-María Synthetic-Example", exact=True)).to_be_visible()
        expect(button("Confirm link")).to_be_disabled()
        expect(button("Create a new openChart patient")).to_have_count(0)
        expect(page.get_by_role("textbox")).to_have_count(0)
        assert trial.links.entry(uid)["state"] == "comparison_required"
        assert not db.execute("SELECT 1 FROM ehr_patient_link_outbox").fetchone()

    if create:
        button("Create a new openChart patient").click()
    else:
        select_chart_patient(page)
        button("Compare records").click()
    page.get_by_role("checkbox").click()
    waiting = page.locator("flt-semantics").get_by_text("The result is pending verification.", exact=False)
    # Timeout before the peer receives anything. A failed lookup must not
    # re-enable selection. Only a pending result permits an explicit retry.
    with patch.object(chart, "exchange", side_effect=TimeoutError) as undelivered:
        button("Create and link" if create else "Confirm link").click()
        expect(waiting).to_be_visible()
        undelivered.assert_called_once()
        request, = undelivered.call_args.args
    with patch.object(chart, "read_result", side_effect=TimeoutError) as lookup:
        with page.expect_response(lambda r: r.url.endswith(".reconcile_ehr_link")) as response:
            button("Check latest request").click()
        assert response.value.status == 409
        lookup.assert_called_once()
        expect(waiting).to_be_visible()
        expect(button("Retry original request")).to_have_count(0)
        expect(button("Create a new openChart patient")).to_have_count(0)
        expect(page.get_by_role("textbox")).to_have_count(0)
    button("Check latest request").click()
    expect(button("Retry original request")).to_be_visible()
    assert not chart.requests
    retry = button("Retry original request")
    if create:
        # No ticket persists in the browser. Reopen the saved selection
        # and approve a fresh comparison without creating a second request.
        reopen()
        button("Review original request").click()
        retry = button("Create and link")
        expect(retry).to_be_disabled()
        expect(button("Create a new openChart patient")).to_have_count(0)
        assert not chart.requests
        page.get_by_role("checkbox").click()
    with patch.object(chart, "exchange", lose_reply):
        retry.click()
        expect(waiting).to_be_visible()
    sent, = chart.requests
    assert sent == request
    uid = sent["link_id"]
    assert trial.links.entry(uid)["state"] == "pending"
    trial.patients["patient-1"].update(legal_name=synthetic_legal_name(corrected=True), revision="rev-2")
    trial.version += 1
    with patch.object(chart, "exchange", side_effect=AssertionError("second link request")):
        if create:
            reopen()
        else:
            button("Check latest request").click()
        compare_again()
        # An edit while staff compare must invalidate the opaque approval.
        trial.patients["patient-1"]["revision"] = "rev-3"
        page.get_by_role("checkbox").click()
        button("Confirm link").click()
        expect(page.locator("flt-semantics").get_by_text("The records changed.", exact=False)).to_be_visible()
        expect(page.get_by_role("checkbox")).to_have_count(0)
        reopen()
        compare_again()
        page.get_by_role("checkbox").click()
        button("Confirm link").click()
        expect(page.get_by_text("Patient linked", exact=True)).to_be_visible()
        stored = trial.links.entry(uid)
        assert stored["recovered"] and stored["state"] == "active"
        assert stored["recheck"]["actor"] == trial.grant.roster_id
        assert stored["result_id"] == chart.replies[sent["message_id"]][1]["message_id"]
        reopen()
        expect(page.get_by_text("Patient linked", exact=True)).to_be_visible()
        assert trial.links.entry(uid) == stored
    assert len(chart.requests) == len(chart.links) == 1 and len(chart.patients) == 1 + int(create)
    assert db.execute("SELECT message_id,link_id,ordinal FROM ehr_patient_link_outbox").fetchall() == [
        (stored["recheck"]["update_id"], uid, trial.version)]
    assert not db.execute("SELECT 1 FROM ehr_patient_link_hold").fetchone()
    assert not errors
    page.close()
    print(width, sent["payload"]["mode"], "fresh comparison" if create else "same-ticket retry",
          "lost reply, stale comparison, original link, signer, one update passed")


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
    def button(label):
        return page.get_by_role("button", name=label, exact=True)

    key = one["link_id"]
    refusal = trial.chart.decide(trial.chart.compare(key), "reject")
    trial.publisher().reviews.receive(refusal, access=trial.chart.access("patient-1"))
    trial.reopen()
    page.reload()
    expect(page.get_by_role("group", name=re.compile("^Date of birth needs review"))).to_be_visible()
    button("Review date of birth").click()
    expect(page.get_by_text("Confirm that Synthetic-Ana Synthetic-María Synthetic-Example", exact=False).first).to_be_visible()
    button("Cancel").click()
    assert len(trial.links.queue()) == 3
    button("Review date of birth").click()
    trial.edit({"preferred_name": "Synthetic Updated"})
    button("Send for review").click()
    expect(button("Reload patient record")).to_be_visible()
    expect(button("Review date of birth")).to_have_count(0)
    assert [job["link_id"] for job in trial.links.queue()].count(key) == 1
    button("Reload patient record").click()
    button("Review date of birth").click()
    button("Send for review").click()
    expect(page.get_by_text("Date of birth queued for EHR review.", exact=False).first).to_be_visible()
    expect(button("Review date of birth")).to_have_count(0)
    trial.reopen()
    assert trial.publisher().drain(limit=5) == ["identity_review"]
    assert trial.chart.holds[key]["review"] != refusal["payload"]["review_id"]
    assert trial.chart.updates[-1]["payload"]["provenance"]["reason"] == "reassertion_after_hold_rejected"
    page.reload()
    expect(page.get_by_text("Identity review required", exact=False).first).to_be_visible()
    assert not errors
    page.close()
    print(width, "rejected DOB, cancel, stale refusal, explicit reassertion and new review after reload passed")
    print(width, "held, rejected and exhausted delivery alerts on patient record survived reload")


def exercise_corrections(browser, trial, width):
    chart = trial.chart
    key = trial.link(chart)
    access = chart.access("patient-1")
    name = synthetic_legal_name(corrected=True)
    corrected = "Synthetic-Ana Synthetic-María Synthetic-Corrected"
    message = chart.request(key, {"legal_name": name})
    assert trial.corrections().receive(message, access=access)["payload"]["result"] == "received"
    errors = []
    page = browser.new_page(viewport={"width": width, "height": 920}, service_workers="block")
    page.set_default_timeout(8000)
    page.on("pageerror", lambda exc: errors.append(str(exc)))
    page.route("**/*", lambda route: intercept(route, trial))
    page.goto(ORIGIN + ROOT + "?scenario=delivery")

    def button(label):
        return page.get_by_role("button", name=label, exact=True)

    expect(page.get_by_role("group", name=re.compile("Correction request.*" + re.escape(corrected)))).to_be_visible()
    button("Apply correction").click()
    button("Cancel").click()
    assert not trial.links.queue() and not trial.links.resolutions()
    button("Apply correction").click()
    trial.move("Synthetic Changed before approval")
    button("Confirm update").click()
    expect(button("Reload patient record")).to_be_visible()
    assert not trial.links.resolutions()
    button("Reload patient record").click()
    button("Apply correction").click()
    button("Confirm update").click()
    expect(page.get_by_role("heading", name=corrected, exact=True)).to_be_visible()
    assert [r["state"] for r in trial.links.items()] == ["applied"]
    assert trial.publisher().drain(limit=5) == ["applied", "applied"]
    assert chart.applied[key]["legal_name"] == name
    assert chart.updates[-1]["payload"]["snapshot"]["legal_name"] == name
    assert chart.updates[-1]["payload"]["correction_request_id"] == message["payload"]["request_id"]
    trial.reopen()
    page.reload()
    expect(page.get_by_role("heading", name=corrected, exact=True)).to_be_visible()
    expect(button("Apply correction")).to_have_count(0)

    dob = chart.request(key, {"birth_date": "1991-07-17"}, source="intake_submission")
    trial.corrections().receive(dob, access=access)
    page.reload()
    button("Decline").click()
    expect(button("Confirm decline")).to_be_disabled()
    button("Reason for declining").click()
    page.get_by_role("menuitem", name="Insufficient evidence", exact=True).click()
    button("Confirm decline").click()
    expect(page.get_by_text("Correction declined.", exact=False).first).to_be_visible()
    expect(button("Decline")).to_have_count(0)
    assert trial.patient("practice", "patient-1")[0]["birth_date"] == "1990-04-07"
    assert trial.links.resolutions()[-1]["payload"]["decline_reason"] == "insufficient_evidence"

    trial.edit({"birth_date": "1990-04-08"})
    assert trial.deliver_last() == "identity_review"
    held = chart.request(key, {"birth_date": "1992-08-20"})
    trial.corrections().receive(held, access=access)
    trial.now += 86400
    assert trial.corrections().escalate() == 1
    trial.reopen()
    page.reload()
    expect(page.get_by_text("Waiting for identity review", exact=False).first).to_be_visible()
    expect(page.get_by_text("Overdue", exact=False).first).to_be_visible()
    assert "1992-08-20" not in page.locator("body").aria_snapshot()
    expect(button("Apply correction")).to_have_count(0)
    expect(button("Decline")).to_have_count(0)
    assert not errors and trial.links.raised_to() == ["controller", "cover"]
    page.close()
    print(width, "correction cancel, stale refusal, approval, reload, coded decline and overdue identity hold passed")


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
            for create in (False, True):
                with TemporaryDirectory() as temp, journal_site(Path(temp)) as fixture:
                    exercise_recovery(browser, fixture, size, create=create)
            with TemporaryDirectory() as temp:
                delivery = PublicationTrial(Path(temp), os.environ["RATIFIED_PATIENT_LINK_SCHEMA"])
                try:
                    with delivery.registry():
                        exercise_delivery(browser, delivery, size)
                finally:
                    delivery.close()
            with TemporaryDirectory() as temp:
                corrections = CorrectionTrial(Path(temp), os.environ["RATIFIED_PATIENT_LINK_SCHEMA"])
                try:
                    with corrections.registry():
                        exercise_corrections(browser, corrections, size)
                finally:
                    corrections.close()
        browser.close()
