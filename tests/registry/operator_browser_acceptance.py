"""Check operator page visibility and reauthorization with an intercepted synthetic API."""

from pathlib import Path
from unittest import TestCase, main

from playwright.sync_api import expect, sync_playwright


ROOT = Path(__file__).resolve().parents[2] / "src/open_practice"
ORIGIN = "https://operator.invalid"
URL = ORIGIN + "/integration-exceptions"
API = ORIGIN + "/api/method/open_practice.www.integration_exceptions.read_counts"


class OperatorBrowserTests(TestCase):
    def test_hide_recheck_and_discard_late_response(self):
        # The portable browser job has no Frappe installation. Supply only the
        # CSRF token and omit the unrelated account header from this fixture.
        template = (ROOT / "www/integration-exceptions.html").read_text(encoding="utf-8")
        html = template.replace("{{ csrf_token }}", "synthetic").replace(
            '{% include "templates/includes/practicelab_header.html" %}', "",
        )
        self.assertNotIn("{{", html)
        self.assertNotIn("{%", html)
        assets = {ORIGIN + "/assets/open_practice/onboarding/" + name: ROOT / "public/onboarding" / name
                  for name in ("integration-exceptions.js", "setup.css")}
        requests = []
        denied = False

        def route(call):
            url = call.request.url
            if url == URL:
                call.fulfill(content_type="text/html", body=html)
            elif url in assets:
                call.fulfill(path=assets[url], content_type="text/css" if url.endswith(".css") else "text/javascript")
            elif url == API:
                requests.append(call.request)
                if denied:
                    call.fulfill(status=403, json={"message": "denied"})
                else:
                    call.fulfill(json={"message": [{"period": "2026-12-11", "total": 2}]})
            else:
                call.abort()

        driver = self.enterContext(sync_playwright())
        browser = driver.chromium.launch(headless=True)
        self.addCleanup(browser.close)
        page = browser.new_page(viewport={"width": 360, "height": 720}, service_workers="block")
        page.route("**/*", route)
        page.set_default_timeout(5000)
        page.goto(URL)
        cells = page.locator("tbody td")
        expect(cells).to_have_text(["2026-12-11", "2"])
        self.assertEqual(len(requests), 1)
        self.assertEqual(requests[0].method, "POST")
        self.assertEqual(requests[0].headers["x-frappe-csrf-token"], "synthetic")
        self.assertFalse(requests[0].post_data)
        self.assertTrue(page.evaluate("document.documentElement.scrollWidth <= innerWidth"))

        # Simulate tab visibility independently of the headless browser's focus model.
        page.evaluate("""() => {
          window.hideTab = hidden => {
            Object.defineProperty(document, "hidden", {value: hidden, configurable: true});
            document.dispatchEvent(new Event("visibilitychange"));
          };
          hideTab(true);
        }""")
        expect(cells).to_have_count(0)
        # This one request deliberately ignores cancellation to exercise the late-result guard.
        page.evaluate("""() => {
          const fetchNow = window.fetch;
          window.fetch = (_, options) => new Promise(resolve => {
            window.fetch = fetchNow;
            window.pendingSignal = options.signal;
            window.deliverLate = () => resolve({ok: true, json: async () => ({
              message: [{period: "2026-12-10", total: 9}]
            })});
          });
          hideTab(false);
          hideTab(true);
        }""")
        self.assertTrue(page.evaluate("pendingSignal.aborted"))
        denied = True
        page.evaluate("hideTab(false)")
        expect(page.get_by_role("status")).to_have_text("Integration exceptions are unavailable.")
        page.evaluate("deliverLate()")
        expect(cells).to_have_count(0)
        expect(page.locator("table")).to_be_hidden()
        self.assertEqual(len(requests), 2)
        denied = False
        page.evaluate("window.dispatchEvent(new Event('pagehide'))")
        expect(cells).to_have_count(0)
        page.evaluate("window.dispatchEvent(new Event('pageshow'))")
        expect(cells).to_have_text(["2026-12-11", "2"])
        self.assertEqual(len(requests), 3)


if __name__ == "__main__":
    main()
