"""Use only against a fresh, disposable instance of the synthetic portal."""

import os
import sys

from playwright.sync_api import sync_playwright

CONFIRM_APPOINTMENTS = "Confirm appointments"
FIND_APPOINTMENTS = "Find appointments"
MY_ACCOUNTS = "My Accounts"
WILLOW_COURT = "Willow Court"
PLAN_ROUNDS = "Plan rounds"
SIGN_IN_AS_MAYA = "Sign in as Maya"
SIGN_OUT = "Sign out"


def click(page, text):
    with page.expect_navigation(wait_until="load"):
        page.get_by_role("button", name=text, exact=True).first.click()
    layout(page)


def layout(page):
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    assert not page.locator("body").inner_text().startswith("Error response")


def see(page, text):
    assert text in page.locator("body").inner_text(), (text, page.locator("body").inner_text()[:500])


def register(page):
    click(page, "Add Login")
    click(page, "Register selected")
    see(page, "awaiting registry match")
    click(page, "Simulate registry match")
    see(page, "Access still requires approval")
    see(page, "Simulate view-only approval")
    assert not page.get_by_text("Schedule family").count()
    click(page, "Simulate practice approval")
    click(page, "Schedule family")


def exercise(browser, url):
    family = browser.new_page(viewport={"width": 1280, "height": 900})
    other = browser.new_page(viewport={"width": 390, "height": 850})
    for page in (family, other):
        page.set_default_timeout(4500)
        page.goto(url)
        layout(page)
    click(family, SIGN_IN_AS_MAYA)
    click(family, "Add Login")
    for name in ("Maya", "Eli", "Theo"):
        family.get_by_label(name + " ·").uncheck()
    click(family, "Register selected")
    click(family, MY_ACCOUNTS)
    click(family, "Withdraw registration for Nia")
    see(family, "Registration withdrawn.")
    register(family)
    click(family, "Dr. Lake")
    click(family, "Thu, Jan 7")
    see(family, "Thu, Jan 7 · Dr. Lake")
    see(family, "14:00–15:30")
    assert family.get_by_role("button", name=CONFIRM_APPOINTMENTS).count() == 1
    click(family, "Morning")
    see(family, "No consecutive visits fit.")
    assert not family.get_by_role("button", name=CONFIRM_APPOINTMENTS).count()
    click(family, "Afternoon")
    see(family, "Thu, Jan 7 · Dr. Lake · Afternoon UTC")
    see(family, "14:00–15:30")
    click(family, "Any time")
    click(family, "Any provider")
    click(family, "Any day")
    click(family, FIND_APPOINTMENTS)
    see(family, "09:00–10:30")
    click(other, "Register")
    click(other, "Simulate email verification")
    click(other, "Sign in as Lea")
    assert not other.get_by_text(PLAN_ROUNDS).count()
    assert not other.get_by_text(WILLOW_COURT).count()
    register(other)
    other.get_by_label("Lea · 30 min").uncheck()
    other.get_by_label("Finn · 20 min").uncheck()
    click(other, "Dr. Aspen")
    click(other, "Tue, Jan 5")
    click(family, CONFIRM_APPOINTMENTS)
    see(family, "Confirmed 4 individual appointments")
    click(other, CONFIRM_APPOINTMENTS)
    see(other, "That time was taken")
    assert not other.get_by_text("Confirmed appointments").count()
    see(other, "Tue, Jan 5 · Dr. Aspen")
    assert not other.get_by_label("Lea · 30 min").is_checked()
    assert not other.get_by_label("Finn · 20 min").is_checked()
    assert not other.get_by_role("button", name=CONFIRM_APPOINTMENTS).count()
    click(other, "Dr. Lake")
    click(other, CONFIRM_APPOINTMENTS)
    see(other, "Confirmed 2 individual appointments")
    see(other, "Jo · Dr. Lake")
    see(other, "Liv · Dr. Lake")
    assert "Nia" not in other.locator("body").inner_text()
    click(other, "Review family access")
    click(other, "Simulate revocation for Finn")
    see(other, "Access ended for this login.")
    assert "Finn · Dependent" not in other.locator("body").inner_text()
    see(other, "Liv · Dr. Lake")
    click(other, "Add Login")
    click(other, "Request new review for Finn")
    click(other, "Simulate registry match")
    click(other, "Simulate view-only approval")
    click(other, MY_ACCOUNTS)
    see(other, "Finn · Dependent · View only")
    print("PASS family review, household isolation, booking race, child-only subset", flush=True)
    click(family, SIGN_OUT)
    click(family, SIGN_IN_AS_MAYA)
    see(family, "Theo · Dr. Aspen")
    click(family, "Visits for Theo")
    see(family, "Next visit")
    see(family, "Dr. Aspen")
    assert "Nia" not in family.locator("body").inner_text()
    click(family, MY_ACCOUNTS)
    click(family, WILLOW_COURT)
    family.get_by_label("Resident N1-2").check()
    family.get_by_label("Resident N1-3").check()
    click(family, "Save draft")
    see(family, "Shared draft · 30 patient minutes")
    see(family, "Weekly rounds preview")
    see(family, "Resident N1-2 · 15 min · Fri Jan 08, Fri Jan 15, Fri Jan 22 · On-demand coverage needs confirmation.")
    see(family, "Requested · 15 patient minutes")
    click(family, SIGN_OUT)
    click(family, SIGN_IN_AS_MAYA)
    click(family, WILLOW_COURT)
    assert family.get_by_label("Resident N1-3").is_checked()
    click(family, "Submit saved draft")
    see(family, "45 patient minutes")
    click(family, MY_ACCOUNTS)
    click(family, PLAN_ROUNDS)
    see(family, "6 requests · 90 patient minutes")
    see(family, "One or two clinicians?")
    see(family, "With one shared kit from 09:30 to 10:30")
    see(family, "3 rostered · 2 eligible · 2 confirmed")
    click(family, "Rebalance week")
    click(family, "Confirm Willow Court closeout")
    see(family, "Requests or estimates changed")
    assert not family.get_by_text("Approve proposal").count()
    for _ in range(2):
        click(family, "Confirm Willow Court closeout")
    see(family, "Forecast · 22 min per resident")
    see(family, "12 min drive in · 8 min setup · 18 min drive back")
    click(family, "Rebalance week")
    see(family, "50 minutes of driving saved")
    see(family, "Monday travel options")
    see(family, "Suggested · Start from Provider home")
    click(family, "Approve proposal")
    see(family, "21 measurements · Approved")
    click(family, MY_ACCOUNTS)
    click(family, WILLOW_COURT)
    see(family, "66 patient minutes")
    assert "Provider home" not in family.locator("body").inner_text()
    family.get_by_label("Resident N1-4").check()
    click(family, "Save draft")
    click(family, "Request only Wed Jan 06")
    see(family, "Requests for Jan 06 sent for practice review.")
    see(family, "Wed Jan 06 · Resident N1-4")
    assert "Wed Jan 13 · Resident N1-4" not in family.locator("body").inner_text()
    click(family, "Withdraw N1-4 · Jan 06")
    family.get_by_label("Resident N1-4").check()
    click(family, "Save draft")
    click(family, "Request 3 on-demand Fridays")
    see(family, "Dated requests awaiting review")
    see(family, "Fri Jan 22 · Resident N1-4 · 22 min · On-demand")
    click(family, "Move N1-4 · Jan 15 to Jan 13")
    see(family, "Wed Jan 13 · Resident N1-4 · 22 min · Flexible")
    click(family, "Move N1-4 · Jan 13 to Jan 11")
    see(family, "Request moved to Jan 11 for N1-4.")
    click(family, "Move N1-4 · Jan 11 to Jan 15")
    see(family, "Request moved to Jan 15 for N1-4. Awaiting practice review. No time is reserved.")
    click(family, "Withdraw N1-4 · Jan 15")
    see(family, "Request withdrawn for N1-4 on Jan 15.")
    assert "Fri Jan 15 · Resident N1-4" not in family.locator("body").inner_text()
    click(family, SIGN_OUT)
    print("PASS roster, closeouts, refreshed estimates, superseded and approved proposal", flush=True)


def persisted(browser, url):
    page = browser.new_page(viewport={"width": 390, "height": 850})
    page.set_default_timeout(4500)
    page.goto(url)
    click(page, SIGN_IN_AS_MAYA)
    see(page, "4 connected patients")
    for name in ("Maya", "Nia", "Eli", "Theo"):
        see(page, name + " · Dr. Aspen")
    click(page, WILLOW_COURT)
    see(page, "66 patient minutes")
    assert "Fri Jan 15 · Resident N1-4" not in page.locator("body").inner_text()
    see(page, "Fri Jan 22 · Resident N1-4")
    click(page, MY_ACCOUNTS)
    click(page, PLAN_ROUNDS)
    see(page, "50 minutes of driving saved")
    see(page, "21 measurements · Approved")
    see(page, "6 requests · 111 patient minutes")
    see(page, "Willow Court · Fri Jan 08 · Resident N1-4 · 22 min · On-demand")
    see(page, "Capacity by requested date")
    see(page, "The overflow comparison assumes a second shift of the same length")
    see(page, "Fri Jan 08 · 1 requested · All pending on-demand confirmation.")
    click(page, "Confirm 120 min · Jan 08 · Dr. Choi")
    see(page, "Fri Jan 08 · 1 requested · 1 fit · 0 pending. Dr. Choi · 120 minutes confirmed")
    see(page, "Fri Jan 22 · 1 requested · All pending on-demand confirmation.")
    click(page, "Confirm 120 min · Jan 08 · Dr. Vale")
    see(page, "Dr. Vale · 120 minutes confirmed · No remaining requests.")
    click(page, "Withdraw coverage · Jan 08 · Dr. Choi")
    see(page, "Dr. Vale · 120 minutes confirmed · Willow Court · N1-4.")
    click(page, "Withdraw coverage · Jan 08 · Dr. Vale")
    see(page, "Fri Jan 08 · 1 requested · All pending on-demand confirmation.")
    click(page, SIGN_OUT)
    click(page, "Sign in as Lea")
    see(page, "Jo · Dr. Lake")
    assert page.get_by_text("Dr. Lake").count() == 2
    print("PASS new browser after restart, saved memberships, bookings, demand, times and proposal")


if __name__ == "__main__":
    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path="/usr/bin/chromium")
        try:
            {"exercise": exercise, "persisted": persisted}[sys.argv[1]](browser, os.environ["DEMO"])
        finally:
            browser.close()
