"""Check the compiled Flutter web client with an ephemeral synthetic practice."""

from argparse import ArgumentParser
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread

from playwright.sync_api import expect, sync_playwright

from server import serve

HOME = "My Accounts"
MAYA = "Sign in as Maya"
WILLOW = "Willow Court"
PLAN = "Plan rounds"


def click(page, label):
    button = page.get_by_role("button", name=label, exact=True).first
    expect(button).to_be_visible(timeout=30000)
    button.click()


def verify(page, url):
    page.goto(url)
    click(page, MAYA)
    click(page, "Add Login")
    click(page, "Register selected")
    click(page, "Simulate registry match")
    expect(page.get_by_role("button", name="Simulate view-only approval", exact=True)).to_be_visible()
    click(page, "Simulate practice approval")
    click(page, "Schedule family")
    adult = page.get_by_role("checkbox", name="Maya · 30 min")
    child = page.get_by_role("checkbox", name="Theo · 20 min")
    adult.click()
    child.click()
    click(page, "Find appointments")
    click(page, "Show more appointments")
    expect(page.get_by_role("button", name="Confirm appointments", exact=True)).to_have_count(16)
    adult.click()
    child.click()
    click(page, "Afternoon")
    expect(page.get_by_role("button", name="Confirm appointments", exact=True)).to_have_count(4)
    click(page, "Dr. Lake")
    click(page, "Thu, Jan 7")
    click(page, "Through Fri, Jan 8")
    expect(page.get_by_role("button", name="Confirm appointments", exact=True)).to_have_count(2)
    click(page, "Thu, Jan 7")
    expect(page.get_by_role("button", name="Confirm appointments", exact=True)).to_have_count(1)
    click(page, "Move Eli before Nia")
    expect(page.get_by_text("14:30 · Eli", exact=False).first).to_be_visible()
    click(page, "Find appointments")
    click(page, "Confirm appointments")
    expect(page.get_by_role("heading", name="Confirmed appointments")).to_be_visible()
    click(page, "Visits for Nia")
    expect(page.get_by_role("heading", name="Next visit", exact=True)).to_be_visible()
    click(page, "Move family together · Thu, Jan 7 · 14:50")
    click(page, "Keep family visits")
    click(page, "Review family cancellation · Thu, Jan 7 · 14:50")
    expect(page.get_by_text("Cancel all 4 visits?", exact=True)).to_be_visible()
    click(page, "Keep family visits")
    click(page, "Cancel visit · Thu, Jan 7 · 14:50")
    click(page, "Keep visit")
    click(page, "Cancel visit · Thu, Jan 7 · 14:50")
    click(page, "Confirm cancellation")
    expect(page.get_by_text("No upcoming confirmed appointments.", exact=True)).to_be_visible()
    click(page, HOME)
    click(page, "Visits for Eli")
    click(page, "Move visit · Thu, Jan 7 · 14:30")
    click(page, "Confirm move to Fri, Jan 8 · 09:30–09:50 UTC · Dr. Aspen · West clinic")
    expect(page.get_by_role("button", name="Move visit · Fri, Jan 8 · 09:30", exact=True)).to_be_visible()
    click(page, HOME)
    click(page, "Review family access")
    click(page, "Simulate revocation for Nia")
    expect(page.get_by_role("button", name="Nia", exact=True)).to_have_count(0)
    expect(page.get_by_role("button", name="Theo", exact=True)).to_be_visible()
    click(page, "Add Login")
    click(page, "Request new review for Nia")
    click(page, "Simulate registry match")
    click(page, "Simulate practice approval")
    click(page, HOME)
    expect(page.get_by_role("button", name="Nia", exact=True)).to_be_visible()
    click(page, WILLOW)
    page.get_by_role("checkbox", name="Resident N1-2").click()
    click(page, "Save draft")
    expect(page.get_by_role("heading", name="Weekly rounds preview", exact=True)).to_be_visible()
    click(page, "Clear draft")
    expect(page.get_by_role("button", name="Clear draft", exact=True)).to_have_count(0)
    resident = page.get_by_role("checkbox", name="Resident N1-2")
    expect(resident).not_to_be_checked()
    resident.click()
    click(page, "Save draft")
    click(page, "Submit saved draft")
    expect(page.get_by_role("heading", name="Requested · 30 patient minutes")).to_be_visible()
    page.get_by_role("checkbox", name="Resident N1-3").click()
    click(page, "Save draft")
    click(page, "Choose a later date")
    click(page, "Request only Fri Mar 05")
    expect(page.get_by_role("button", name="Withdraw N1-3 · Jan 15", exact=True)).to_have_count(0)
    click(page, "Withdraw N1-3 · Mar 05")
    page.get_by_role("checkbox", name="Resident N1-3").click()
    click(page, "Save draft")
    click(page, "Every 2 weeks · Wed Jan 06, Wed Jan 20, Wed Feb 03")
    for day in ("Jan 06", "Jan 20", "Feb 03"):
        click(page, f"Withdraw N1-3 · {day}")
    page.get_by_role("checkbox", name="Resident N1-3").click()
    click(page, "Save draft")
    click(page, "Request 3 Mondays")
    expect(page.get_by_role("heading", name="Dated requests awaiting review")).to_be_visible()
    click(page, "Move N1-3 · Jan 11 to Jan 13")
    click(page, "Move N1-3 · Jan 13 to Jan 15")
    click(page, "Move N1-3 · Jan 15 to Jan 11")
    click(page, "Withdraw N1-3 · Jan 11")
    expect(page.get_by_role("button", name="Withdraw N1-3 · Jan 11", exact=True)).to_have_count(0)
    expect(page.get_by_role("button", name="Withdraw N1-3 · Jan 18", exact=True)).to_be_visible()
    click(page, "Move N1-3 · Jan 18 to Jan 22")
    click(page, HOME)
    click(page, PLAN)
    expect(page.get_by_role("heading", name="5 requests · 75 patient minutes")).to_be_visible()
    expect(page.get_by_role("heading", name="Capacity by requested date", exact=True)).to_be_visible()
    expect(page.get_by_text("Separate one-clinician option", exact=False).first).to_be_visible()
    expect(page.get_by_text("No second shift needed", exact=False).first).to_be_visible()
    click(page, "Confirm 120 min · Jan 22 · Dr. Vale")
    expect(page.get_by_text("Dr. Vale · 120 minutes confirmed · Willow Court", exact=False).first).to_be_visible()
    expect(page.get_by_text("Willow Court · 09:15–09:35 UTC · 1 visit", exact=False).first).to_be_visible()
    click(page, "Withdraw coverage · Jan 22 · Dr. Vale")
    click(page, "Confirm 120 min · Jan 22 · Dr. Choi")
    expect(page.get_by_text("Willow Court · 09:06–09:26 UTC · 1 visit", exact=False).first).to_be_visible()
    shift = page.get_by_role("heading", name="Fri Jan 22 · 120 minutes confirmed · Dr. Choi", exact=True)
    expect(shift).to_be_visible()
    for i in range(3):
        click(page, "Confirm Willow Court closeout")
        expect(page.get_by_text(f"{i + 1} of 3 reviewed", exact=False).first).to_be_visible()
    expect(page.get_by_role("heading", name="5 requests · 89 patient minutes")).to_be_visible()
    expect(page.get_by_role("heading", name="One or two clinicians?", exact=True)).to_be_visible()
    expect(page.get_by_text("With one shared kit", exact=False).first).to_be_visible()
    click(page, "Rebalance week")
    click(page, "Approve proposal")
    expect(page.get_by_role("heading", name="Weekly proposal · Approved")).to_be_visible()
    click(page, HOME)
    click(page, "Oak Terrace")
    for ref in ("N2-2", "N2-3"):
        page.get_by_role("checkbox", name=f"Resident {ref}").click()
    click(page, "Save draft")
    click(page, "Request only Mon Jan 04")
    click(page, "Move 2 requests · Jan 04 to Jan 06")
    click(page, "Review withdrawal · 2 requests · Jan 06")
    click(page, "Keep requests")
    click(page, "Review withdrawal · 2 requests · Jan 06")
    click(page, "Confirm withdrawal")
    expect(page.get_by_role("button", name="Withdraw N2-2 · Jan 06", exact=True)).to_have_count(0)
    page.get_by_role("checkbox", name="Resident N2-2").click()
    click(page, "Save draft")
    click(page, "Request Mondays and Wednesdays for 3 weeks")
    expect(page.get_by_role("button", name="Withdraw N2-2 · Jan 20", exact=True)).to_be_visible()
    page.get_by_role("checkbox", name="Resident N2-3").click()
    click(page, "Save draft")
    click(page, "Every 4 weeks · Fri Jan 08, Fri Feb 05, Fri Mar 05")
    expect(page.get_by_role("button", name="Withdraw N2-3 · Mar 05", exact=True)).to_be_visible()
    expect(page.get_by_text("Pending by date · 9 visits · 135 patient minutes", exact=False)).to_be_visible()
    expect(page.get_by_text("Fri Mar 05 · 1 visit · 15 patient minutes", exact=False)).to_be_visible()
    click(page, "Sign out")
    click(page, MAYA)
    expect(page.get_by_role("heading", name="Confirmed appointments")).to_be_visible()
    click(page, PLAN)
    expect(page.get_by_role("heading", name="Weekly proposal · Approved")).to_be_visible()


def run(browser, build, width):
    with TemporaryDirectory() as folder, serve(folder, port=0, web=build) as server:
        thread = Thread(target=server.serve_forever)
        thread.start()
        page = browser.new_page(viewport={"width": width, "height": 850})
        try:
            verify(page, f"http://127.0.0.1:{server.server_port}/flutter/")
            print(f"PASS Flutter {width} · registration, booking, facility and weekly review", flush=True)
        finally:
            page.close()
            server.shutdown()
            thread.join()


if __name__ == "__main__":
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("build", type=Path)
    parser.add_argument("--chromium")
    args = parser.parse_args()
    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=args.chromium)
        try:
            for width in (1280, 390):
                run(browser, args.build, width)
        finally:
            browser.close()
