"""Playwright check of the loopback fixture. Supply disposable logins on stdin only."""

import json
import sys

from playwright.sync_api import expect, sync_playwright

ORIGIN = "https://127.0.0.1:9443"


def click(page, label):
    button = page.get_by_role("button", name=label, exact=True).first
    expect(button).to_be_visible(timeout=25000)
    button.click()


def heading(page, label):
    expect(page.get_by_role("heading", name=label, exact=True).first).to_be_visible(timeout=20000)


def login(browser, creds, role, width=1280):
    ctx = browser.new_context(ignore_https_errors=True, viewport=dict(width=width, height=900))
    ctx.route(
        "**/*",
        lambda route: route.continue_() if route.request.url.startswith(ORIGIN + "/") else route.abort(),
    )
    page = ctx.new_page()
    page.goto(ORIGIN + "/flutter/")
    click(page, "Login")
    page.get_by_label("Email").fill(creds[role]["email"])
    page.get_by_label("Password").fill(creds[role]["password"])
    click(page, "Sign in")
    heading(page, "My Accounts")
    return page


def first_run(family, staff, shift):
    click(family, "Add Login")
    heading(family, "Confirm household details")
    click(family, "Register selected")
    heading(family, "My Accounts")
    expect(family.get_by_role("button", name="Schedule family")).to_have_count(0)
    click(staff, "Review registrations")
    for person in ("Maya", "Alex", "Sam", "Jo"):
        click(staff, "Approve " + person)
        expect(staff.get_by_role("button", name="Approve " + person)).to_have_count(0)
    heading(staff, "No pending registrations")
    click(family, "My Accounts")
    click(family, "Schedule family")
    click(family, "Find appointments")
    heading(family, "Consecutive appointments")
    click(family, "Confirm appointments")
    heading(family, "Confirmed appointments")
    click(shift, "Willow Court")
    heading(shift, "Residents")
    for resident in ("A1", "A2", "A3"):
        shift.get_by_role("checkbox", name="Resident " + resident).click()
    click(shift, "Save for next shift")
    heading(shift, "Shared draft")
    click(staff, "My Accounts")
    click(staff, "Willow Court")
    heading(staff, "Shared draft")
    click(staff, "Add to rounds")
    heading(staff, "Awaiting review")


def verify(browser, creds, fresh):
    family = login(browser, creds, "Maya", 390)
    staff = login(browser, creds, "Staff")
    shift = login(browser, creds, "Shift")
    expect(shift.get_by_role("button", name="Maple House")).to_have_count(0)
    expect(family.get_by_role("button", name="Review registrations")).to_have_count(0)
    if fresh:
        first_run(family, staff, shift)
    family.reload()
    heading(family, "Confirmed appointments")
    for name, time in (("Maya", "09:00"), ("Alex", "09:30"), ("Sam", "09:50"), ("Jo", "10:10")):
        expect(family.get_by_text(name + " · ").filter(has_text=time).first).to_be_visible(timeout=15000)
    shift.reload()
    click(shift, "Willow Court")
    heading(shift, "Awaiting review")
    expect(shift.get_by_text("3 requests · 45 minutes").first).to_be_visible()
    staff.reload()
    click(staff, "Plan rounds")
    heading(staff, "Rounds demand")
    expect(staff.get_by_text("145 patient minutes").first).to_be_visible()
    expect(staff.get_by_text("Preview only. No visit is booked.").first).to_be_visible()
    for page in (shift, staff, family):
        click(page, "Sign out")
        heading(page, "Welcome to your portal")
    print("PASS authenticated family appointments, facility handoff and staff capacity")


def main():
    if sys.argv[1:] not in ([], ["--fresh"]):
        raise SystemExit("Use --fresh once on an empty fixture, or no arguments to verify saved results.")
    creds = json.load(sys.stdin)
    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path="/usr/bin/chromium", headless=True)
        try:
            verify(browser, creds, bool(sys.argv[1:]))
        finally:
            browser.close()


if __name__ == "__main__":
    main()
