"""Exercise two owner sessions against one isolated practice dashboard."""

import json
import os

from playwright.sync_api import expect, sync_playwright

assert os.environ["QA_EHR_DISPOSABLE"] == "1"
ORIGIN = "http://practice-qa.localhost:18245"
owners = json.loads(os.environ["QA_OWNERS"])


def sign_in(browser, owner):
    page = browser.new_page()
    page.set_default_timeout(20000)
    assert page.goto(ORIGIN + "/").ok
    expect(page.locator("#start-openchart")).to_have_count(0)
    status = page.evaluate("""async fields => (await fetch("/api/method/login", {
        method: "POST", body: new URLSearchParams(fields)
    })).status""", dict(usr=owner["login"], pwd=os.environ["QA_START_PASSWORD"]))
    assert status == 200
    assert page.goto(ORIGIN + "/?practice=" + owner["practice"]).ok
    expect(page.get_by_role("heading", name="My Practice", exact=True)).to_be_visible()
    expect(page.locator("#active-practice")).to_have_text(owner["title"])
    return page


def start(page, owner):
    action = page.get_by_role("button", name="Start with openChart", exact=True)
    expect(action).to_be_visible()
    with page.expect_response("**/api/method/open_practice.openchart_setup.start") as response:
        action.click()
    assert response.value.ok
    assert response.value.request.post_data_json == {"practice": owner["practice"]}
    expect(page.locator("#openchart-status")).to_contain_text("Setting up")
    assert page.reload().ok
    expect(page.locator("#openchart-status")).to_contain_text("Setting up")
    expect(action).to_have_count(0)


with sync_playwright() as pw:
    browser = pw.chromium.launch(executable_path="/usr/bin/chromium", args=[
        "--no-proxy-server", "--disable-background-networking",
        "--host-resolver-rules=MAP practice-qa.localhost 127.0.0.1",
    ])
    try:
        pages = [sign_in(browser, item) for item in owners]
        for page, owner in zip(pages, owners, strict=True):
            start(page, owner)
        for page in pages:
            expect(page.locator(".chart-setup strong")).to_have_text("Connected", timeout=900000)
            assert page.reload().ok
            expect(page.locator(".chart-setup strong")).to_have_text("Connected")
            expect(page.locator("#start-openchart")).to_have_count(0)
        pages[0].locator(".dashboard-picker summary").click()
        pages[0].locator(".dashboard-picker a").filter(has_text=owners[1]["title"]).click()
        expect(pages[0].locator("#active-practice")).to_have_text(owners[1]["title"])
        expect(pages[0].locator(".chart-setup")).to_have_count(0)
        print(json.dumps(dict(browser=browser.version, button_clicks=2, pending_reloads=2,
                              confirmed_reloads=2, provider_panel_hidden=True)), flush=True)
    finally:
        browser.close()
