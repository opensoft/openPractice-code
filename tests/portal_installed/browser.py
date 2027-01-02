"""Playwright check of the loopback fixture. Supply disposable logins on stdin only."""

import json
import re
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
    click(staff, "My Accounts")
    click(staff, "Pine Lodge")
    for resident in ("C1", "C2"):
        staff.get_by_role("checkbox", name="Resident " + resident).click()
    click(staff, "Request three weekly rounds")
    heading(staff, "Awaiting review")
    expect(staff.get_by_text("6 requests · 90 minutes").first).to_be_visible()


def review_changes(family, shift, staff):
    click(family, "Choose visits to cancel")
    heading(family, "Select appointments")
    family.get_by_role("checkbox", name="Alex · ").click()
    click(family, "Review cancellation")
    heading(family, "Review selected visits")
    expect(family.get_by_text("Alex · ").first).to_be_visible()
    expect(family.get_by_text("Sam · ")).to_have_count(0)
    click(family, "Keep appointments")
    heading(family, "Confirmed appointments")
    expect(family.get_by_text("Alex · ").first).to_be_visible()

    click(family, "Choose visits to move")
    heading(family, "Select appointments")
    for name in ("Alex", "Jo"):
        family.get_by_role("checkbox", name=name + " · ").click()
    click(family, "Review new times")
    heading(family, "Review replacement appointments")
    expect(family.get_by_role("button", name="Confirm move")).to_be_visible()
    heading(family, "Other available times")
    alternate = family.get_by_role("button", name=re.compile("^Review · ")).first
    label = alternate.inner_text()
    alternate.click()
    expect(family.get_by_role("button", name=label, exact=True)).to_have_count(0)
    heading(family, "Review replacement appointments")
    click(family, "Keep appointments")
    heading(family, "Confirmed appointments")

    click(shift, "Review dates for Resident A1")
    heading(shift, "Review request dates")
    shift.get_by_role("button", name=re.compile("^Choose date · ")).first.click()
    expect(shift.get_by_role("button", name="Confirm request date")).to_be_visible(timeout=15000)
    click(shift, "Keep current requests")
    heading(shift, "Awaiting review")
    expect(shift.get_by_text("Resident A1 · Any date").first).to_be_visible()

    click(staff, "Review Friday coverage · Pine Lodge")
    heading(staff, "Review Friday coverage")
    expect(staff.get_by_text("0 pending after confirmation").first).to_be_visible()
    expect(staff.get_by_text("85 patient minutes").first).to_be_visible()
    expect(staff.get_by_role("button", name="Confirm Friday coverage · Pine Lodge")).to_be_visible()
    click(staff, "Keep current coverage")
    heading(staff, "Rounds demand")
    expect(staff.get_by_role("button", name="Review Friday coverage · Pine Lodge")).to_be_visible()
    click(staff, "Review visits · Willow Court")
    heading(staff, "Review rounds visits")
    expect(staff.get_by_text("13:20 · Resident ").first).to_be_visible()
    expect(staff.get_by_role("button", name="Confirm visits · Willow Court")).to_be_visible()
    click(staff, "Keep requests")
    heading(staff, "Rounds demand")
    review_capacity(shift, staff)
    print("PASS family alternatives, resident date, coverage, fixed publication and team reviews")


def review_capacity(shift, staff):
    heading(shift, "Published rounds")
    shift.get_by_role("button", name=re.compile("^Review fixed shift ")).click()
    heading(shift, "Review fixed shift")
    expect(shift.get_by_text("3 to book · 0 still pending").first).to_be_visible()
    expect(shift.get_by_text("Clinician")).to_have_count(0)
    click(shift, "Back to roster")
    heading(shift, "Awaiting review")
    click(staff, "Review visits · Cedar Grove")
    heading(staff, "Review rounds visits")
    expect(staff.get_by_text("2 eligible · 2 used").first).to_be_visible()
    expect(staff.get_by_text("4 to book · 1 still pending").first).to_be_visible()
    click(staff, "Keep requests")
    heading(staff, "Rounds demand")


def verify(browser, creds, mode):
    family = login(browser, creds, "Maya", 390)
    staff = login(browser, creds, "Staff")
    shift = login(browser, creds, "Shift")
    expect(shift.get_by_role("button", name="Maple House")).to_have_count(0)
    expect(family.get_by_role("button", name="Review registrations")).to_have_count(0)
    if mode == "--fresh":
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
    if mode in ("--fresh", "--review"):
        review_changes(family, shift, staff)
    for page in (shift, staff, family):
        click(page, "Sign out")
        heading(page, "Welcome to your portal")
    print("PASS authenticated family appointments, facility handoff and staff capacity")


def main():
    if sys.argv[1:] not in ([], ["--fresh"], ["--review"]):
        raise SystemExit(
            "Use --fresh on an empty fixture, --review on the walkthrough, or no arguments to verify."
        )
    creds = json.load(sys.stdin)
    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path="/usr/bin/chromium", headless=True)
        try:
            verify(browser, creds, sys.argv[1] if sys.argv[1:] else None)
        finally:
            browser.close()


if __name__ == "__main__":
    main()
