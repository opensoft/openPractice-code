"""Run inside the disposable QA browser, with a fresh synthetic owner login."""

import json
import os
from playwright.sync_api import sync_playwright, expect

assert os.environ["QA_EHR_DISPOSABLE"] == "1"
origin = "http://practice-qa.localhost:18245"
with sync_playwright() as pw:
    browser = pw.chromium.launch(executable_path="/usr/bin/chromium",
                                 args=["--disable-background-networking", "--no-proxy-server",
                                       "--host-resolver-rules=MAP practice-qa.localhost 127.0.0.1"])
    try:
        page = browser.new_page()
        page.set_default_timeout(8000)
        guest = page.goto(origin + "/")
        assert guest.ok, ("guest", guest.status)
        expect(page.locator("#start-openchart")).to_have_count(0)
        status = page.evaluate("""async fields => {
            const result = await fetch("/api/method/login", {
                method: "POST", body: new URLSearchParams(fields)
            });
            return result.status;
        }""", {"usr": os.environ["QA_START_OWNER"], "pwd": os.environ["QA_START_PASSWORD"]})
        assert status == 200, ("login", status)
        result = page.goto(origin + "/")
        assert result.ok, ("home", result.status)
        assert page.url.startswith(origin + "/")
        expect(page.get_by_role("heading", name="My Practice", exact=True)).to_be_visible()
        action = page.get_by_role("button", name="Start with openChart", exact=True)
        expect(action).to_be_visible()
        with page.expect_response("**/api/method/open_practice.openchart_setup.start") as started:
            action.click()
        assert started.value.ok, ("start", started.value.status)
        # The application checks the JSON before reloading. After navigation,
        # Chromium can discard the previous document's response body.
        connected = page.locator(".chart-setup strong")
        expect(connected).to_have_text("Connected")
        page.reload()
        expect(connected).to_have_text("Connected")
        expect(action).to_have_count(0)
        print(json.dumps({"browser": browser.version, "connected_after_reload": True}), flush=True)
    finally:
        browser.close()
