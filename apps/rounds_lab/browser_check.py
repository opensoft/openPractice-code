"""Local Chromium exercise of the synthetic walkthrough. No external site or credentials."""
import os
from threading import Thread

from playwright.sync_api import expect, sync_playwright

from server import serve

MY_ACCOUNTS = "My Accounts"
WILLOW = "Willow Court"
RESIDENT_A4 = "Resident A4"
ADD_LOGIN = "Add Login"
SIGN_IN = "Sign in"
SCHEDULE_FAMILY = "Schedule family"
FIND_APPOINTMENTS = "Find appointments"
UPDATE_PREVIEW = "Update preview"
APPROVE_ACCESS = "Simulate practice approval"
BACK = "Back to route"
WEEK = "Rebalance week"


def exercise(page, url):
    page.set_default_timeout(5000)
    page.goto(url)

    def click(label):
        page.get_by_role("button", name=label, exact=True).click()

    def visible(label):
        expect(page.get_by_text(label, exact=True)).to_be_visible()

    def fits():
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")

    fits()
    click("Login")
    click(SIGN_IN)
    visible(MY_ACCOUNTS)
    click(ADD_LOGIN)
    page.get_by_label("Reuse household details").check()
    page.get_by_label("Separate contact for a selected person").select_option("eli")
    click("Register selected")
    visible("Awaiting review")
    visible("Pending · Separate contact · Shared guarantor")
    page.get_by_label("Keep pending").select_option("eli")
    click("Simulate partial approval")
    click(SCHEDULE_FAMILY)
    expect(page.get_by_label("Eli Lane")).to_have_count(0)
    click(FIND_APPOINTMENTS)
    visible("70 min together")
    click(MY_ACCOUNTS)
    click("Review pending registrations")
    click(APPROVE_ACCESS)
    click(SCHEDULE_FAMILY)
    fits()
    click(FIND_APPOINTMENTS)
    visible("90 min together")
    click("9:00 AM – 10:30 AM")
    visible("4 appointments confirmed")
    page.get_by_label("Nia Lane").check()
    page.get_by_label("Eli Lane").check()
    click("Move selected visits")
    visible("40 min together")
    click("9:00 AM – 9:40 AM")
    visible("4 appointments confirmed")
    expect(page.get_by_text("Mon Jan 11", exact=False)).to_have_count(2)
    fits()
    click(MY_ACCOUNTS)
    click(WILLOW)
    fits()
    click("Recurring rounds")
    resident = page.get_by_role("combobox", name="Resident", exact=True)
    resident.select_option("A5")
    click(UPDATE_PREVIEW)
    visible("0 available · 6 pending")
    resident.select_option("A4")
    click(UPDATE_PREVIEW)
    expect(resident).to_have_value("A4")
    visible("5 available · 1 pending")
    visible("On-demand coverage needs confirmation.")
    page.get_by_label("Skip Wed, Jan 06").check()
    click(UPDATE_PREVIEW)
    visible("4 available · 1 pending")
    fits()
    page.get_by_label("Visit pattern").select_option("Every fourth Monday")
    click(UPDATE_PREVIEW)
    visible("3 available · 0 pending")
    click("Back to roster")
    page.get_by_label(RESIDENT_A4).check()
    click("Add to rounds")
    visible("4 requests")
    assert "Resident B1" not in page.locator("main").inner_text()
    click(MY_ACCOUNTS)
    click("Plan rounds")
    visible("1 pending")
    fits()
    click("Split weekly requests")
    visible("3 fit · 1 pending")
    visible("Awaiting coverage · 0 min available")
    click("Simulate Friday coverage")
    visible("4 fit · 0 pending")
    visible("15 of 30 min allocated")
    fits()
    page.get_by_label("Facility").select_option("B")
    click("Load roster")
    visible("2 fit · 0 pending")
    click(BACK)
    page.get_by_label("Start from").select_option("office")
    page.get_by_label("Target margin").select_option("30")
    click("Recalculate")
    visible("2 pending")
    visible("$578.58")
    click(WEEK)
    visible("60 min saved")
    click("Simulate new booking")
    click("Approve proposal")
    visible("The booking changed. Approval was blocked.")
    click("Refresh proposal")
    visible("Revision 2 · manual")
    click("Approve proposal")
    visible("Proposal approved. The calendar is unchanged.")
    fits()
    click(BACK)
    click("Compare estimates")
    visible("3 samples · 1 excluded")
    fits()
    click("Use reviewed times")
    click(WEEK)
    visible("65 min saved")
    click(BACK)
    click("Compare clinicians")
    visible("9 of 9 visits fit")
    page.get_by_label("Coverage scenario").select_option("shared")
    click("Compare capacity")
    visible("7 of 9 visits fit")
    visible("2 pending")
    fits()
    click(BACK)
    click("Simulate transfer")
    visible("1 request held for review")
    click(MY_ACCOUNTS)
    click(WILLOW)
    assert RESIDENT_A4 not in page.locator("main").inner_text()
    click(MY_ACCOUNTS)
    click("Oak Terrace")
    expect(page.get_by_label(RESIDENT_A4)).to_be_visible()
    click("Sign out")
    click("Login")
    click("Register")
    click("Simulate email verification")
    visible("Email verified")
    click(SIGN_IN)
    visible(MY_ACCOUNTS)
    for label in ("Nia", WILLOW, "Plan rounds"):
        assert label not in page.locator("main").inner_text()
    click(ADD_LOGIN)
    page.get_by_role("checkbox", name="Maya Lane").uncheck()
    click("Register selected")
    click(APPROVE_ACCESS)
    click(SCHEDULE_FAMILY)
    click(FIND_APPOINTMENTS)
    visible("60 min together")
    fits()
    for path in ("Link existing patient", "Accept invitation"):
        click("Sign out")
        click("Login")
        click(SIGN_IN)
        click(ADD_LOGIN)
        fits()
        click(path)
        if path == "Link existing patient":
            visible("Awaiting review")
            click(APPROVE_ACCESS)
        click(SCHEDULE_FAMILY)
        click(FIND_APPOINTMENTS)
        visible("30 min together")


if __name__ == "__main__":
    with serve("127.0.0.1", 0) as server, sync_playwright() as pw:
        Thread(target=server.serve_forever, daemon=True).start()
        browser = pw.chromium.launch(executable_path=os.getenv("CHROMIUM_PATH"))
        try:
            for width in (1280, 390):
                page = browser.new_page(viewport={"width": width, "height": 880})
                exercise(page, f"http://127.0.0.1:{server.server_port}/")
                print(f"Passed at {width}px")
                page.close()
        finally:
            browser.close()
            server.shutdown()
