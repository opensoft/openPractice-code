"""Use only against a fresh, disposable instance of the synthetic portal."""

import os
import sys

from playwright.sync_api import sync_playwright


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
    click(family, "Sign in as Maya")
    register(family)
    click(family, "Find appointments")
    see(family, "09:00–10:30")
    click(other, "Register")
    click(other, "Simulate email verification")
    click(other, "Sign in as Lea")
    assert not other.get_by_text("Plan rounds").count()
    assert not other.get_by_text("Willow Court").count()
    register(other)
    click(other, "Find appointments")
    click(family, "Confirm appointments")
    see(family, "Confirmed 4 individual appointments")
    click(other, "Confirm appointments")
    see(other, "That time was taken")
    assert not other.get_by_text("Confirmed appointments").count()
    other.get_by_label("Lea · 30 min").uncheck()
    other.get_by_label("Finn · 20 min").uncheck()
    click(other, "Find appointments")
    click(other, "Confirm appointments")
    see(other, "Confirmed 2 individual appointments")
    see(other, "Jo · Dr. Lake")
    see(other, "Liv · Dr. Lake")
    assert "Nia" not in other.locator("body").inner_text()
    print("PASS family review, household isolation, booking race, child-only subset", flush=True)
    click(family, "Sign out")
    click(family, "Sign in as Maya")
    see(family, "Theo · Dr. Aspen")
    click(family, "Willow Court")
    family.get_by_label("Resident N1-2").check()
    family.get_by_label("Resident N1-3").check()
    click(family, "Add to rounds")
    see(family, "45 patient minutes")
    click(family, "My Accounts")
    click(family, "Plan rounds")
    see(family, "6 requests · 90 patient minutes")
    click(family, "Rebalance week")
    click(family, "Confirm Willow Court closeout")
    see(family, "Requests or estimates changed")
    assert not family.get_by_text("Approve proposal").count()
    for _ in range(2):
        click(family, "Confirm Willow Court closeout")
    see(family, "Forecast · 22 min per resident")
    see(family, "12 min drive in · 8 min setup")
    click(family, "Rebalance week")
    see(family, "50 minutes of driving saved")
    click(family, "Approve proposal")
    see(family, "18 measurements · Approved")
    click(family, "My Accounts")
    click(family, "Willow Court")
    see(family, "66 patient minutes")
    click(family, "Sign out")
    print("PASS roster, closeouts, refreshed estimates, superseded and approved proposal", flush=True)


def persisted(browser, url):
    page = browser.new_page(viewport={"width": 390, "height": 850})
    page.set_default_timeout(4500)
    page.goto(url)
    click(page, "Sign in as Maya")
    see(page, "4 connected patients")
    for name in ("Maya", "Nia", "Eli", "Theo"):
        see(page, name + " · Dr. Aspen")
    click(page, "Willow Court")
    see(page, "66 patient minutes")
    click(page, "My Accounts")
    click(page, "Plan rounds")
    see(page, "50 minutes of driving saved")
    see(page, "18 measurements · Approved")
    see(page, "6 requests · 111 patient minutes")
    click(page, "Sign out")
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
