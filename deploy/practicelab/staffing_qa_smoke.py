"""Exercise Staffing QA's booking picker and result rendering in a browser."""

import os
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from playwright.sync_api import expect, sync_playwright


ORIGIN = "http://staffing-qa.test"
APP = Path(__file__).resolve().parents[2] / "src" / "open_practice"
DAY = "2026-12-03"
TODAY = "2026-12-04"
REFERENCES = ["visit-" + suffix * 64 for suffix in ("a", "b", "c")]
OPTIONS = [
    {"reference": reference, "time": time, "local_minute": minute,
     "location": "clinic", "location_name": "Demo clinic"}
    for reference, time, minute in zip(
        REFERENCES, ("09:10+00:00", "09:10", "09:20"), ("09:10", "09:10", "09:20"), strict=True,
    )
]


def verify(page, *, legacy_api=False):
    runs = {}
    starts = []
    company = "Synthetic Practice Staffing QA"
    options = [row.copy() for row in OPTIONS]
    if legacy_api:
        for row in options:
            row["time"] = row.pop("local_minute")

    def handle(route):
        url = urlsplit(route.request.url)
        if url.path == "/staffing-qa":
            route.fulfill(path=APP / "www" / "staffing-qa.html", content_type="text/html")
            return
        if url.path.startswith("/assets/open_practice/"):
            route.fulfill(path=APP / "public" / url.path.removeprefix("/assets/open_practice/"))
            return
        method = url.path.rsplit(".", 1)[-1]
        if method == "overview":
            assert route.request.method == "POST"
            result = {"company": company, "today": TODAY, "runs": runs}
        elif method == "booking_options":
            result = options if parse_qs(url.query)["day"] == [DAY] else []
        elif method == "start":
            request = route.request.post_data_json
            starts.append(request)
            provider = request["provider"]
            pending = "pending_float" if provider == "T-26" else "pending_float_claim"
            times_by_reference = {row["reference"]: row["time"] for row in options}
            result = {"status": "Running", "events": [{"stage": pending}],
                      "bookings": [{"name": ref, "day": DAY, "slot": times_by_reference[ref]}
                                   for ref in request["booking_ids"]]}
            runs[provider] = result
        else:
            route.fulfill(status=404)
            return
        route.fulfill(json={"message": result})

    page.route(ORIGIN + "/**", handle)
    page.goto(ORIGIN + "/staffing-qa")
    date = page.get_by_label("Booking date")
    first = page.get_by_label("First procedure")
    second = page.get_by_label("Second procedure")
    openhr = page.get_by_role("button", name="Run T-26")
    teams = page.get_by_role("button", name="Run T-13")
    expect(openhr).to_be_disabled()
    expect(date).to_have_value(TODAY)
    expect(page.get_by_text("No saved procedure bookings on this date.")).to_be_visible()
    date.fill(DAY)
    expect(first).to_be_enabled()
    first.select_option(REFERENCES[2])
    expect(second).to_be_disabled()
    expect(teams).to_be_disabled()
    first.select_option(REFERENCES[0])
    expect(second.locator("option")).to_have_count(2)
    expect(first.locator("option:checked")).to_contain_text(options[0]["time"])
    expect(second.locator("option").last).to_contain_text(options[1]["time"])
    second.select_option(REFERENCES[1])

    page.reload()
    expect(date).to_have_value(DAY)
    expect(first).to_have_value(REFERENCES[0])
    expect(second).to_have_value(REFERENCES[1])
    expect(openhr).to_be_enabled()
    expect(teams).to_be_enabled()
    assert starts == []

    openhr.click()
    expect(page.get_by_text("Float is pending openHR confirmation.")).to_be_visible()
    expect(openhr).to_be_disabled()
    teams.click()
    expect(page.get_by_text("The float claimed the open shift and is pending publication.")).to_be_visible()
    expect(teams).to_be_disabled()
    booking_summary = page.get_by_text(f"Bookings aaaaaaaa and bbbbbbbb · {DAY} at 09:10 Mountain time")
    expect(booking_summary).to_have_count(2)
    assert starts == [{"provider": provider, "booking_ids": REFERENCES[:2]} for provider in ("T-26", "T-13")]

    for provider, completed in (("T-26", "confirmed_float"), ("T-13", "confirmed_published_float")):
        runs[provider]["status"] = "Passed"
        runs[provider]["events"].append({"stage": completed})
        runs[provider]["outcome"] = {"arrival": "09:12", "actual_rn_minutes_short": 2,
                                     "actual_gap_start": "09:10", "actual_gap_end": "09:12"}
    page.reload()
    expect(page.get_by_text("Approved 09:12 arrival left 2 RN-minutes short (09:10–09:12).")).to_have_count(2)
    expect(page.get_by_text("openHR confirmed the float. Planned coverage is complete.")).to_be_visible()
    expect(page.get_by_text("Teams published the float. Planned coverage is complete.")).to_be_visible()
    expect(booking_summary).to_have_count(2)
    expect(date).to_have_value(DAY)
    expect(first).to_have_value(REFERENCES[0])
    expect(second).to_have_value(REFERENCES[1])

    options.pop(1)
    page.reload()
    expect(date).to_have_value(DAY)
    expect(first).to_have_value(REFERENCES[0])
    expect(second).to_have_value("")
    expect(teams).to_be_disabled()

    company = "Another Synthetic Practice"
    page.reload()
    expect(page.locator("#practice")).to_have_text(company)
    expect(date).to_have_value(TODAY)
    expect(first).to_have_value("")
    print("Staffing QA restored the booking pair after reload and displayed pending, confirmation, and approved results.")


if __name__ == "__main__":
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(channel=os.environ.get("PRACTICELAB_BROWSER_CHANNEL"))
        try:
            verify(browser.new_page())
            verify(browser.new_page(), legacy_api=True)
        finally:
            browser.close()
