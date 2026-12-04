"""Verify saved Staffing QA results and booking selections through a hosted reload."""

import json
import sys
from datetime import date
from pathlib import Path

from playwright.sync_api import expect, sync_playwright

BASE = "https://openpractice.opensoft.dev"
RESULTS = {
    "T-26": (
        "pending_float",
        "confirmed_float",
        "Float is pending openHR confirmation.",
        "openHR confirmed the float. Planned coverage is complete.",
    ),
    "T-13": (
        "pending_float_claim",
        "confirmed_published_float",
        "The float claimed the open shift and is pending publication.",
        "Teams published the float. Planned coverage is complete.",
    ),
}
RECEIPT = Path("staffing-qa.json")
PROCEDURE_FIELDS = ("First procedure", "Second procedure")
RESULT_LINE = "Approved 09:12 arrival left 2 RN-minutes short (09:10–09:12)."


class VerificationError(RuntimeError):
    pass


def require(condition, reason):
    if not condition:
        raise VerificationError(reason)

def check_results(page, practice, day, suffixes):
    expect(page.get_by_role("heading", name="Staffing QA", exact=True)).to_be_visible()
    expect(page.locator("#practice")).to_have_text(practice)
    response = page.request.get(BASE + "/api/method/open_practice.frappe_staffing_qa.overview")
    require(response.ok, "The Staffing QA overview request failed.")
    overview = response.json()["message"]
    require(overview["company"] == practice, "The saved results belong to a different practice.")
    results = {}
    for provider, (pending, confirmed, pending_text, confirmed_text) in RESULTS.items():
        run = overview["runs"][provider]
        ordered_bookings = [booking["name"][-8:] for booking in run["bookings"]]
        require(sorted(ordered_bookings) == sorted(suffixes), f"The {provider} result belongs to different bookings.")
        panel = page.locator(f'[data-provider="{provider}"]')
        expect(panel.locator(".status")).to_have_text("Passed")
        expect(panel.locator(".run-bookings")).to_contain_text(
            f"Bookings {ordered_bookings[0]} and {ordered_bookings[1]} · {day} at 09:10 Mountain time"
        )
        expect(panel.get_by_text(pending_text, exact=True)).to_be_visible()
        expect(panel.get_by_text(confirmed_text, exact=True)).to_be_visible()
        expect(panel.locator(".outcome")).to_have_text(RESULT_LINE)
        require(run["id"] and run["status"] == "Passed", f"The {provider} result is missing or did not pass.")
        require(all((booking["day"], booking["slot"]) == (day, "09:10") for booking in run["bookings"]),
                f"The {provider} result belongs to a different date or time.")
        stages = [event["stage"] for event in run["events"]]
        require(pending in stages and confirmed in stages and stages.index(pending) < stages.index(confirmed),
                f"The {provider} events did not show the float pending before confirmation.")
        outcome = run["outcome"]
        require((outcome["arrival"], outcome["actual_gap_start"], outcome["actual_gap_end"],
                 outcome["actual_rn_minutes_short"]) == ("09:12", "09:10", "09:12", 2),
                f"The {provider} result did not show a two RN-minute shortfall.")
        results[provider] = {"run_id": run["id"], "status": run["status"], "outcome": outcome}
    return results


def select_bookings(page, day, suffixes):
    booking_date = page.get_by_label("Booking date")
    if booking_date.input_value() != day:
        booking_date.fill(day)
    selections = []
    for field, suffix in zip(PROCEDURE_FIELDS, suffixes, strict=True):
        select = page.get_by_label(field)
        option = select.locator("option", has_text=suffix)
        expect(option).to_have_count(1, timeout=20000)
        value = option.get_attribute("value")
        label = option.text_content()
        require(value and value.endswith(suffix) and label, f"The {field} option did not match the booking.")
        select.select_option(value)
        selections.append((value, label))
    return selections


def main():
    facts = json.load(sys.stdin.buffer)
    day = date.fromisoformat(facts["date"]).isoformat()
    practice, suffixes = facts["practice"], facts["bookings"]
    proof = {"image": facts["image"], "booking_date": day}
    stage = "authenticate the PracticeLab verification session"
    try:
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(channel="chromium")
            try:
                context = browser.new_context()
                context.add_cookies([{"name": "sid", "value": facts.pop("sid"), "url": BASE,
                                      "secure": True, "httpOnly": True}])
                page = context.new_page()
                identity = page.request.get(BASE + "/api/method/frappe.auth.get_logged_user")
                require(identity.ok and identity.json()["message"] == facts["user"],
                        "The temporary session did not authenticate the expected account.")
                response = page.goto(BASE + "/staffing-qa", wait_until="domcontentloaded", timeout=35000)
                require(response and response.ok, "The Staffing QA page did not load.")

                stage = "check both saved results and select their bookings"
                before = check_results(page, practice, day, suffixes)
                selections = select_bookings(page, day, suffixes)

                stage = "reload Staffing QA and verify the results and selections"
                page.reload(wait_until="domcontentloaded", timeout=35000)
                require(check_results(page, practice, day, suffixes) == before,
                        "The saved results changed after reload.")
                expect(page.get_by_label("Booking date")).to_have_value(day, timeout=20000)
                for field, (value, label) in zip(PROCEDURE_FIELDS, selections, strict=True):
                    select = page.get_by_label(field)
                    expect(select).to_have_value(value, timeout=20000)
                    expect(select.locator("option:checked")).to_have_text(label)

                expect(page.locator('[data-provider="T-13"] .auth')).to_be_hidden()
                page.screenshot(path=RECEIPT.with_suffix(".png"), full_page=True)
                proof.update(status="Passed", results=before, bookings=[label for _, label in selections],
                             full_reload=True)
            finally:
                browser.close()
    except Exception as error:
        detail = str(error) if isinstance(error, VerificationError) else type(error).__name__
        proof.update(status="Failed", stage=stage, detail=detail)

    with RECEIPT.open("x", encoding="utf-8") as report:
        json.dump(proof, report, indent=2)
        report.write("\n")
    print(json.dumps(proof), flush=True)
    return int(proof["status"] != "Passed")


if __name__ == "__main__":
    raise SystemExit(main())
