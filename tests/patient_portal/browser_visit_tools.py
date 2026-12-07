"""Verify the portal components in Chromium with a synthetic appointment source."""

import argparse
from datetime import datetime, timezone
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from uuid import UUID

from playwright.sync_api import expect, sync_playwright

from open_practice.patient_portal.calendar import render_appointment_calendar


HEALTHLINC = "https://healthlinc.example.test/app"


class PortalFixture(SimpleHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def do_POST(self):
        if self.path != "/calendar" or self.headers.get("X-Portal-Fixture") != "confirmed":
            self.send_error(404)
            return
        self.server.downloads += 1
        attachment = render_appointment_calendar(
            calendar_uid=UUID("afd326d9-b4ce-4f31-aa1c-dc5db7cf1261"),
            starts_at=datetime(2026, 12, 7, 16, 15, tzinfo=timezone.utc),
            time_zone="America/Denver",
            location="Synthetic Clinic",
            issued_at=datetime(2026, 12, 7, 12, 0, tzinfo=timezone.utc),
        )
        self.send_response(200)
        self.send_header("Content-Type", "text/calendar; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(attachment)


def verify(browser, server):
    host, port = server.server_address
    base = f"http://{host}:{port}"
    context = browser.new_context(viewport={"width": 390, "height": 844}, accept_downloads=True)
    context.add_cookies([{"name": "session", "value": "synthetic-do-not-forward", "url": base}])
    page = context.new_page()
    outgoing = []

    def serve_web_fallback(route):
        outgoing.append((route.request.url, route.request.all_headers()))
        route.fulfill(
            status=200,
            content_type="text/html",
            body="<html><title>Synthetic HealthLinc web fallback</title></html>",
        )

    context.route(HEALTHLINC, serve_web_fallback)
    page.goto(base + "/?session=synthetic-do-not-forward")
    expect(page.get_by_role("heading", name="Practice help")).to_be_visible(timeout=30_000)
    schedule = page.get_by_role("button", name="Call scheduling")
    billing = page.get_by_role("button", name="Call billing")
    calendar = page.get_by_role("button", name="Download calendar entry")
    healthlinc = page.get_by_role("button", name="Open HealthLinc")
    expect(schedule).to_be_visible()
    expect(billing).to_be_visible()
    assert server.downloads == 0 and not outgoing

    calendar.focus()
    with page.expect_download(timeout=30_000) as info:
        page.keyboard.press("Enter")
    download = info.value
    assert download.suggested_filename == "appointment.ics"
    attachment = Path(download.path()).read_bytes()
    assert b"SUMMARY:Appointment\r\n" in attachment
    assert b"DTSTART:20261207T161500Z\r\n" in attachment
    assert b"LOCATION:Synthetic Clinic\r\n" in attachment
    assert b"2026-12-07 09:15 (America/Denver)" in attachment
    assert b"https:" not in attachment and b"session" not in attachment
    assert server.downloads == 1
    expect(page.get_by_text("Calendar download started.")).to_be_visible()

    healthlinc.focus()
    with context.expect_page(timeout=30_000) as external:
        page.keyboard.press("Enter")
    fallback = external.value
    expect(fallback).to_have_title("Synthetic HealthLinc web fallback")
    assert fallback.url == HEALTHLINC and len(outgoing) == 1
    assert outgoing[0][0] == HEALTHLINC
    assert not ({"referer", "authorization", "cookie"} & outgoing[0][1].keys())
    assert fallback.evaluate("window.opener === null")
    fallback.close()
    expect(schedule).to_be_visible()

    page.goto(base + "/?visit=unavailable&healthlinc=unavailable")
    expect(page.get_by_role("heading", name="Practice help")).to_be_visible(timeout=30_000)
    expect(page.get_by_role("button", name="Call scheduling")).to_be_visible()
    expect(page.get_by_role("button", name="Call billing")).to_be_visible()
    expect(page.get_by_role("button", name="Download calendar entry")).to_have_count(0)
    expect(page.get_by_role("button", name="Open HealthLinc")).to_have_count(0)
    assert server.downloads == 1
    context.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("assets", type=Path)
    args = parser.parse_args()
    assets = args.assets.resolve()
    if not (assets / "main.dart.js").is_file():
        parser.error("Build the Flutter browser fixture before running this test.")
    handler = partial(PortalFixture, directory=assets)
    with ThreadingHTTPServer(("127.0.0.1", 0), handler) as server:
        server.downloads = 0
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with sync_playwright() as playwright:
                browser = playwright.chromium.launch()
                verify(browser, server)
                browser.close()
        finally:
            server.shutdown()
            thread.join()
    print("PASS: Portal fixture downloaded a neutral calendar and opened the HealthLinc fallback without forwarding credentials.")


if __name__ == "__main__":
    main()
