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


def fixture_calendar(**changes):
    fields = dict(
        calendar_uid=UUID("afd326d9-b4ce-4f31-aa1c-dc5db7cf1261"),
        starts_at=datetime(2026, 12, 7, 16, 15, tzinfo=timezone.utc),
        time_zone="America/Denver",
        location="Synthetic Clinic",
        issued_at=datetime(2026, 12, 7, 12, 0, tzinfo=timezone.utc),
    )
    return render_appointment_calendar(**{**fields, **changes})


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
        response = self.server.calendar_response
        if response is None:
            self.server.downloads += 1
            response = (200, "text/calendar; charset=utf-8", fixture_calendar())
        status, mime, attachment = response
        self.send_response(status)
        self.send_header("Content-Type", mime)
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(attachment)


def observe_announcements(page):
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
    observe_announcements(page)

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


def incomplete_appointments():
    # Change one property of an otherwise valid response at a time.
    good = fixture_calendar()
    fields = {line.partition(b":")[0]: line for line in good.split(b"\r\n") if line}
    yield good[:-2]
    yield good.replace(b"\r\n", b"\r\r\n \n", 1)
    yield good.replace(b"\r\n", b"\r")
    yield good.replace(b"\r\n", b"\n")
    yield good.replace(b"America/Denver", b"UTC")
    yield good.replace(b"America/Denver", b"Not/AZone")
    for key in (b"VERSION", b"UID", b"DTSTAMP", b"DESCRIPTION"):
        yield good.replace(fields[key] + b"\r\n", b"")
    yield good.replace(b" (America/Denver)", b"")
    for label in (rb"Clinic\nNorth", rb"Clinic\NNorth", b"Clinic\\", b"Clinic;North", b"Clinic,North"):
        yield good.replace(b"Synthetic Clinic", label)
    yield good.replace(b"Synthetic Clinic", b"../visit/example")
    yield good.replace(b"Synthetic Clinic", b"https://portal.example.test/visit")
    yield good.replace(b"09:15 (America/Denver)", b"25:90 (America/Denver)")
    yield good.replace(fields[b"UID"], b"UID:unrelated")
    # The issue date has no display time to mask normalization of February 30.
    yield good.replace(fields[b"DTSTAMP"], b"DTSTAMP:20260230T120000Z")
    yield good.replace(fields[b"SUMMARY"], b"SUMMARY:Other")
    for extra in (
        fields[b"DTSTART"],
        b"DTSTART:20261207T171500Z",
        b"DTEND:20261207T150000Z",
        b"SUMMARY:Other",
        b"URL:https://portal.example.test/other",
        b"ATTENDEE:mailto:example@example.test",
    ):
        yield good.replace(b"END:VEVENT", extra + b"\r\nEND:VEVENT")


def focus_calendar(page, base):
    page.goto(base + "/")
    button = page.get_by_role("button", name="Download calendar entry")
    expect(button).to_be_visible(timeout=30_000)
    observe_announcements(page)
    page.keyboard.press("Tab")
    expect(button).to_be_focused()
    return button


def keyboard_download(page, button, calendar_url, expected):
    page.evaluate("window.calendarAnnouncements.length = 0")
    with page.expect_download() as saved:
        with page.expect_response(calendar_url) as response:
            page.keyboard.press("Enter")
        assert response.value.status == 200
        page.wait_for_function(
            "() => window.calendarAnnouncements.some(text => /failed|started/.test(text))"
        )
        messages = page.evaluate("window.calendarAnnouncements")
        assert "Calendar download started." in messages, messages
        assert "Calendar download failed. Try again or call scheduling." not in messages
    assert saved.value.suggested_filename == "appointment.ics"
    assert Path(saved.value.path()).read_bytes() == expected
    expect(button).to_be_focused()


def verify_unusable_calendar_responses(browser, server):
    """An outage can return a successful HTTP status without an appointment."""
    host, port = server.server_address
    base = f"http://{host}:{port}"
    calendar_url = base + "/calendar"
    server.calendar_requests = 1  # Skip the fixture's initial simulated 503.
    server.downloads = 0

    responses = (
        (204, "text/calendar", b""),
        (200, "text/calendar", b""),
        (200, "text/calendar", b"\xff"),
        (200, "text/html", b"<html>Service unavailable</html>"),
        (200, "text/calendar", b"BEGIN:VCALENDAR\r\nBEGIN:VEVENT\r\nSUMMARY:Appointment\r\n"
                               b"END:VEVENT\r\nEND:VCALENDAR\r\n"),
        (200, "text/calendar", b"BEGIN:VCALENDAR\r\nVERSION:2.0\r\nBEGIN:VEVENT\r\n"),
        (200, "text/calendar", b"BEGIN:VCALENDAR\r\nBEGIN:VEVENT\r\nEND:VEVENT\r\nEND:VCALENDAR\r\n"),
        *((200, "text/calendar", data) for data in incomplete_appointments()),
    )
    for case, (status, mime, body) in enumerate(responses, start=1):
        # Each visit gets its own download history. Keep the failure and its
        # keyboard retry on the same page, with no intervening focus change.
        print(f"Checking calendar response {case}/{len(responses)} and retry", flush=True)
        with browser.new_page(viewport={"width": 320, "height": 740}, accept_downloads=True) as page:
            downloads = []
            page.on("download", lambda file, sink=downloads: sink.append(file))
            button = focus_calendar(page, base)
            # Switch the same fixture endpoint only after observing the failed
            # response. A one-shot browser route can race its removal on retry.
            server.calendar_response = (status, mime, body)
            with page.expect_response(calendar_url) as failed:
                page.keyboard.press("Enter")
            assert failed.value.status == status
            page.wait_for_function(
                "() => window.calendarAnnouncements.some(text => /failed|started/.test(text))"
            )
            messages = page.evaluate("window.calendarAnnouncements")
            assert "Calendar download failed. Try again or call scheduling." in messages, (status, mime, messages)
            assert "Calendar download started." not in messages
            expect(button).to_be_focused()
            expect(page.get_by_role("button", name="Call scheduling")).to_be_visible()
            assert not downloads and server.downloads == case - 1

            server.calendar_response = None
            keyboard_download(page, button, calendar_url, fixture_calendar())
            assert server.calendar_requests == 1 + 2 * case
            assert len(downloads) == 1 and server.downloads == case
    assert server.downloads == len(responses)

    # Both a remote visit and a folded public label are valid projections.
    for data in (
        fixture_calendar(location=None, time_zone="UTC"),
        fixture_calendar(starts_at=datetime(2026, 3, 8, 7, 0, tzinfo=timezone.utc)),
        # Both occurrences of the autumn 01:30 in Denver are valid.
        fixture_calendar(starts_at=datetime(2026, 11, 1, 7, 30, tzinfo=timezone.utc)),
        fixture_calendar(starts_at=datetime(2026, 11, 1, 8, 30, tzinfo=timezone.utc)),
        fixture_calendar(location=r"; Clinic, room \north"),
        fixture_calendar(
            location="Clínica Norte, Suite 2; " + "ó" * 60,
            ends_at=datetime(2026, 12, 7, 17, tzinfo=timezone.utc),
        ),
    ):
        with browser.new_page(viewport={"width": 320, "height": 740}, accept_downloads=True) as page:
            button = focus_calendar(page, base)
            server.calendar_response = (200, "text/calendar", data)
            keyboard_download(page, button, calendar_url, data)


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
        server.calendar_response = None
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with sync_playwright() as playwright:
                browser = playwright.chromium.launch()
                verify(browser, server)
                verify_retry_without_scheduling(browser, server)
                verify_unusable_calendar_responses(browser, server)
                browser.close()
        finally:
            server.finish_failed_request.set()
            server.shutdown()
            thread.join()
    print("PASS: Calendar response checks, keyboard retry, status, neutral attachment and HealthLinc navigation.")


if __name__ == "__main__":
    main()
