"""Verify the portal components in Chromium with a synthetic appointment source."""

import argparse
from datetime import datetime, timezone
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Event, Thread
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
        self.server.calendar_requests += 1
        if self.server.calendar_requests == 1:
            if self.server.finish_failed_request.wait(timeout=30):
                self.send_error(503)
            else:
                self.send_error(408)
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
    context = browser.new_context(viewport={"width": 320, "height": 740}, accept_downloads=True)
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
    page.locator('[aria-live="polite"]').evaluate(
        """node => {
            const announcements = [];
            window.calendarAnnouncements = announcements;
            new MutationObserver(() => {
                const message = node.textContent.trim();
                if (message) announcements.push(message);
            }).observe(node, {childList: true, characterData: true, subtree: true});
        }"""
    )

    def expect_announcement(message):
        page.wait_for_function("(message) => window.calendarAnnouncements.includes(message)", arg=message)

    assert server.calendar_requests == 0 and not outgoing

    page.keyboard.press("Tab")
    expect(calendar).to_be_focused()
    page.keyboard.press("Enter")
    expect_announcement("Preparing your calendar entry.")
    page.keyboard.press("Enter")
    server.finish_failed_request.set()
    expect_announcement("Calendar download failed. Try again or call scheduling.")
    expect(calendar).to_be_focused()
    assert server.calendar_requests == 1 and server.downloads == 0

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
    assert server.calendar_requests == 2 and server.downloads == 1
    expect_announcement("Calendar download started.")
    expect(calendar).to_be_focused()

    for control in (schedule, billing, healthlinc):
        page.keyboard.press("Tab")
        expect(control).to_be_focused()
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


def verify_retry_without_scheduling(browser, server):
    host, port = server.server_address
    server.calendar_requests = 0
    server.downloads = 0
    page = browser.new_page(viewport={"width": 320, "height": 740}, accept_downloads=True)
    try:
        page.goto(f"http://{host}:{port}/?scheduling=unavailable")
        calendar = page.get_by_role("button", name="Download calendar entry")
        billing = page.get_by_role("button", name="Call billing")
        expect(calendar).to_be_visible(timeout=30_000)
        expect(page.get_by_role("button", name="Call scheduling")).to_have_count(0)
        expect(billing).to_be_visible()
        page.keyboard.press("Tab")
        expect(calendar).to_be_focused()
        page.keyboard.press("Enter")
        expect(page.locator('[aria-live="polite"]')).to_have_text("Calendar download failed. Try again.")
        expect(calendar).to_be_focused()
        assert server.calendar_requests == 1 and server.downloads == 0

        with page.expect_download(timeout=30_000) as info:
            page.keyboard.press("Enter")
        assert info.value.suggested_filename == "appointment.ics"
        assert server.calendar_requests == 2 and server.downloads == 1
        page.keyboard.press("Tab")
        expect(billing).to_be_focused()
    finally:
        page.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("assets", type=Path)
    args = parser.parse_args()
    assets = args.assets.resolve()
    if not (assets / "main.dart.js").is_file():
        parser.error("Build the Flutter browser fixture before running this test.")
    handler = partial(PortalFixture, directory=assets)
    with ThreadingHTTPServer(("127.0.0.1", 0), handler) as server:
        server.calendar_requests = 0
        server.downloads = 0
        server.finish_failed_request = Event()
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with sync_playwright() as playwright:
                browser = playwright.chromium.launch()
                verify(browser, server)
                verify_retry_without_scheduling(browser, server)
                browser.close()
        finally:
            server.finish_failed_request.set()
            server.shutdown()
            thread.join()
    print("PASS: Keyboard calendar retry, live status, neutral attachment and private HealthLinc navigation.")


if __name__ == "__main__":
    main()
