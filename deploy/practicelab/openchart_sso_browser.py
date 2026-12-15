"""One real interactive sign-in, independent clinical sessions, then withdrawal."""

import json
import os
import sys
from urllib.parse import parse_qs, urlsplit

from playwright.sync_api import expect, sync_playwright

assert os.environ["QA_EHR_DISPOSABLE"] == "1"
hub = "http://practice-qa.localhost:18245"
fixture = json.load(open("/workspace/qa-oidc.json"))
offices = json.loads(os.environ["QA_OFFICES"])
prompts, silent = [], []


def observe(response):
    url = urlsplit(response.url)
    if url.hostname == "identity.test" and response.request.resource_type == "document":
        if response.status == 200:
            prompts.append(url.path)
        if url.path.endswith("/auth") and parse_qs(url.query).get("prompt") == ["none"]:
            silent.append(response.status)


def open_chart(page, office):
    expect(page.locator("#active-practice")).to_have_text(office["title"])
    page.get_by_role("button", name="Open openChart", exact=True).click()
    page.wait_for_url("http://" + office["host"] + ":18245/clinical-workspace")
    expect(page.locator("#chart-office")).to_have_text(office["title"])
    expect(page.locator("#chart-role")).to_have_text("Clinician")
    assert page.reload().ok
    expect(page.locator("#chart-office")).to_have_text(office["title"])


def switch_to(page, office):
    page.locator(".dashboard-picker summary").click()
    page.locator(".dashboard-picker a").filter(has_text=office["title"]).click()
    expect(page.locator("#active-practice")).to_have_text(office["title"])


with sync_playwright() as pw:
    browser = pw.chromium.launch(executable_path="/usr/bin/chromium", args=[
        "--disable-background-networking", "--no-proxy-server",
        "--host-resolver-rules=MAP *.localhost 127.0.0.1",
        "--ignore-certificate-errors-spki-list=" + fixture["spki"],
    ])
    try:
        page = browser.new_page()
        page.set_default_timeout(20000)
        page.on("response", observe)
        assert page.goto(hub + "/start").ok
        page.locator("#work-email").fill(fixture["provider"])
        page.get_by_role("button", name="Next", exact=True).click()
        page.locator("#password").wait_for()
        assert urlsplit(page.url).hostname == "identity.test"
        if page.locator("#username").is_editable():
            page.locator("#username").fill(fixture["provider"])
        page.locator("#password").fill(fixture["password"])
        page.locator("#kc-login").click()
        page.wait_for_url(hub + "/my-practices")
        assert len(prompts) == 1
        assert page.goto(hub + "/?practice=" + offices[0]["practice"]).ok
        for index in (0, 1, 0):
            if silent:
                page.get_by_role("link", name="Return to My Practice").click()
                expect(page.locator("#active-practice")).to_have_text(offices[1 - index]["title"])
                switch_to(page, offices[index])
            open_chart(page, offices[index])
        assert len(silent) == 3 and len(prompts) == 1
        print("REMOVE_FIRST", flush=True)
        assert sys.stdin.readline().strip() == "REMOVED"
        page.reload()
        expect(page.locator("#chart-office")).to_have_count(0)
        expect(page.locator("#chart-unavailable")).to_be_visible()
        page.get_by_role("link", name="Return to My Practice").click()
        expect(page.locator("#active-practice")).to_have_text(offices[1]["title"])
        expect(page.locator(".dashboard-picker")).to_have_count(0)
        open_chart(page, offices[1])
        assert len(prompts) == 1 and len(silent) == 4
        print(json.dumps(dict(interactive_sign_ins=len(prompts), silent_launches=len(silent),
                              sites=2, selected_practice_returns=2, repeat_visit=True, removed_office_denied=True,
                              second_office_still_available=True)), flush=True)
    finally:
        browser.close()
