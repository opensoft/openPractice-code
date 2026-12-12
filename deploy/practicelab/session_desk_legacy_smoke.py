"""Exercise the Session Desk browser against saved pre-upgrade appointment times."""

import json
import os
import re
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread

from playwright.sync_api import expect, sync_playwright

from open_practice.session_desk import SessionDesk, make_server


def stored_appointments(desk):
    with closing(desk.connect()) as connection:
        return connection.execute("SELECT * FROM appointments ORDER BY id").fetchall()


def retry_booking(page, minute):
    page.get_by_role("button", name="New appointment").click()
    booking = page.get_by_role("dialog", name="New appointment")
    booking.get_by_label("Patient", exact=True).select_option("demo-01")
    booking.get_by_label("Location", exact=True).select_option("clinic")
    booking.get_by_label("Time", exact=True).fill(minute)
    booking.get_by_role("button", name="Book appointment").click()
    return booking


def verify_slot_formats(page):
    # Old schedules use the same canonical ISO offsets as local_booking_minute.
    slots = {
        "01:30-06:00:15": "1:30 AM UTC-06:00:15",
        "01:30+05:30": "1:30 AM UTC+05:30",
        "01:30-06:00:00.200000": "1:30 AM UTC-06:00:00.200000",
        "01:30-00:00": "Time unavailable",
        "01:30-06:00:00": "Time unavailable",
        "01:30-06:00:15.000000": "Time unavailable",
        "01:30-00:00:00.000001": "Time unavailable",
        "01:30-06:00<em>other</em>": "Time unavailable",
    }
    labels = page.evaluate("""values => values.map(value => {
        const element = document.createElement("div");
        element.innerHTML = displaySlot(value);
        return element.textContent;
    })""", list(slots))
    assert labels == list(slots.values()), labels


def verify_repeated_hour(page, desk):
    day = "2027-11-07"
    first, second = [
        desk.book({"patient": "demo-01", "location": "clinic", "mode": "in-person", "day": day, "time": slot})
        for slot in ("01:30", "01:31")
    ]
    with closing(desk.connect()) as connection, connection:
        connection.executemany("UPDATE appointments SET time = ? WHERE id = ?", [
            ("01:30-06:00", first["id"]), ("01:30-07:00", second["id"]),
        ])
    original = stored_appointments(desk)
    page.reload()
    expect(page.get_by_role("button", name="New appointment")).to_be_enabled()
    page.get_by_label("Schedule date").fill(day)
    expect(page.locator("#appointments time")).to_have_count(2)
    for row, offset in ((first, "-06:00"), (second, "-07:00")):
        label = f"1:30 AM UTC{offset}"
        appointment = page.get_by_role("button", name=re.compile(re.escape(label)))
        expect(appointment).to_have_count(1)
        appointment.press("Enter")
        expect(appointment).to_be_focused()
        expect(appointment).to_have_attribute("aria-pressed", "true")
        expect(appointment).to_have_attribute("data-appointment", str(row["id"]))
        expect(page.locator("#session .session-description").first).to_contain_text(label)
    with page.expect_response(lambda response: response.request.method == "POST"
                              and response.url.endswith("/api/appointments")) as retry:
        booking = retry_booking(page, "01:30")
    assert retry.value.status == 409
    expect(booking).to_contain_text("Multiple saved appointments use this time.")
    assert stored_appointments(desk) == original
    booking.get_by_role("button", name="Cancel").click()

    page.get_by_role("button", name="Register arrival").click()
    expect(page.get_by_role("button", name="Mark patient ready")).to_be_visible()
    expect(page.locator("#session .session-description").first).to_contain_text("1:30 AM UTC-07:00")
    current = stored_appointments(desk)
    assert [row for row in current if row["id"] != second["id"]] == [
        row for row in original if row["id"] != second["id"]
    ]
    changed, = [row for row in current if row["id"] == second["id"]]
    assert changed["time"] == "01:30-07:00"
    assert [event["stage"] for event in json.loads(changed["events"])] == ["scheduled", "available"]
    print("Repeated clinic times stayed distinct. Retry returned 409 and only the second appointment advanced.")


def verify(page, desk, url):
    page.clock.set_fixed_time("2027-01-12T16:00:00Z")
    page.goto(url)
    expect(page.get_by_role("button", name="New appointment")).to_be_enabled()
    day = page.get_by_label("Schedule date").input_value()
    for patient, slot in (("demo-01", "09:10"), ("demo-02", "09:20"), ("demo-03", "09:30")):
        desk.book({"patient": patient, "day": day, "time": slot, "location": "clinic", "mode": "in-person"})
    with closing(desk.connect()) as connection, connection:
        connection.execute("UPDATE appointments SET time = '09:10-07:00' WHERE patient = 'demo-01'")
        connection.execute("UPDATE appointments SET time = '09:30+00:00' WHERE patient = 'demo-03'")
    original = stored_appointments(desk)

    page.reload()
    times = page.locator("#appointments time")
    expect(times).to_have_text(["9:10 AM", "9:20 AM", "9:30 AM"])
    expect(times.first).to_have_attribute("datetime", "09:10")
    times.last.click()
    expect(page.locator("#session .session-description").first).to_contain_text("9:30 AM")

    booking = retry_booking(page, "09:10")
    expect(booking).to_be_hidden()
    selected = page.locator(".appointment[aria-pressed=true]")
    expect(selected).to_have_attribute("data-appointment", str(original[0]["id"]))
    expect(page.locator("#session .session-description").first).to_contain_text("9:10 AM")
    expect(times).to_have_count(3)
    assert stored_appointments(desk) == original
    print("Session Desk displayed mixed saved times and reused the original appointment on retry.")
    verify_slot_formats(page)
    verify_repeated_hour(page, desk)


if __name__ == "__main__":
    with TemporaryDirectory() as directory, sync_playwright() as playwright:
        desk = SessionDesk(Path(directory) / "sessions.sqlite3")
        with make_server(desk, port=0) as server:
            thread = Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                browser = playwright.chromium.launch(channel=os.environ.get("PRACTICELAB_BROWSER_CHANNEL"))
                verify(browser.new_page(), desk, f"http://127.0.0.1:{server.server_port}")
                browser.close()
            finally:
                server.shutdown()
                thread.join()
