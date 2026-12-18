"""Fail a synthetic read without sending a request or logging its headers."""

import traceback
from unittest.mock import patch

from playwright.sync_api import Error, Route, sync_playwright

import browser_acceptance as registry


def check_failed_read(browser, method):
    page = browser.new_page()
    page.set_default_timeout(3_000)
    endpoint = registry.BASE.rstrip("/") + registry.PREFIX + method
    page.route("**/*", lambda route: route.abort())
    page.route(registry.BASE, lambda route: route.fulfill(
        content_type="text/html",
        body=f"""<button onclick="fetch('{endpoint}', {{method:'POST'}}).catch(() => {{}})">Read</button>""",
    ))
    page.goto(registry.BASE)
    marker = "test-only-forwarding-marker"
    error = Error(f"Call log: Cookie: sid={marker} X-Frappe-CSRF-Token: {marker}")
    try:
        with patch.object(Route, "fetch", side_effect=error) as fetch:
            try:
                registry.click_method(page, "Read", method)
            except AssertionError as exc:
                assert marker not in traceback.format_exc(), "Read failure exposed a simulated header"
                assert str(exc) == "Registry read forwarding failed"
                assert "TimeoutError" not in traceback.format_exc()
            else:
                raise AssertionError("Read failure was ignored")
            fetch.assert_called_once()
            assert fetch.call_args.kwargs["max_retries"] == 0
            assert fetch.call_args.kwargs["max_redirects"] == 0
            assert 0 < fetch.call_args.kwargs["timeout"] < 20_000
    finally:
        page.close()


if __name__ == "__main__":
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        try:
            for method in ("read_patient", "read_review", "list_sessions"):
                check_failed_read(browser, method)
        finally:
            browser.close()
    print("Registry read errors omit simulated credentials and stop on request failure.")
