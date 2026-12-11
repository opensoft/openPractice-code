"""Exercise the Session Desk browser against saved pre-upgrade appointment times."""

import os
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread

from playwright.sync_api import expect, sync_playwright

from open_practice.session_desk import SessionDesk, make_server


def stored_appointments(desk):
    with closing(desk.connect()) as connection:
        return connection.execute("SELECT * FROM appointments ORDER BY id").fetchall()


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

    page.get_by_role("button", name="New appointment").click()
    booking = page.get_by_role("dialog", name="New appointment")
    booking.get_by_label("Patient", exact=True).select_option("demo-01")
    booking.get_by_label("Location", exact=True).select_option("clinic")
    booking.get_by_label("Time", exact=True).fill("09:10")
    booking.get_by_role("button", name="Book appointment").click()
    expect(booking).to_be_hidden()
    selected = page.locator(".appointment[aria-pressed=true]")
    expect(selected).to_have_attribute("data-appointment", str(original[0]["id"]))
    expect(page.locator("#session .session-description").first).to_contain_text("9:10 AM")
    expect(times).to_have_count(3)
    assert stored_appointments(desk) == original
    print("Session Desk displayed mixed saved times and reused the original appointment on retry.")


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
