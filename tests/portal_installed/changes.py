"""Exercise all three final decisions under one rollback-only installed fixture transaction."""

import json
import os
from secrets import token_hex

import frappe
import frappe.sessions
import registry_bench_acceptance as fixture
from werkzeug.wrappers import Request

from open_practice import frappe_session_desk as desk
from open_practice.patient_portal.installed import rounds
from open_practice.patient_portal.installed.api import View
from open_practice.patient_portal.installed.store import Store
from open_practice.patient_portal.installed.workflows import dispatch


def prohibit_commit():
    raise RuntimeError("This fixture must roll back.")


def begin(user):
    # Local CLI test actors only. The separate browser suite exercises real sign-in.
    if user not in (fixture.DESK_ONLY, fixture.SETUP_ONLY, fixture.REGISTRAR):
        raise frappe.PermissionError
    frappe.set_user(user)
    frappe.session.sid = token_hex(24)
    frappe.session.data.csrf_token = token_hex(24)
    return dispatch(View(), "home", None)


def choose(screen, label, choices=(), *, heading=None):
    actions = [a for s in screen["sections"] for a in s["actions"]] + screen["navigation"]
    (key,) = [a["key"] for a in actions if a["label"] == label]
    groups = [s for s in screen["sections"] if heading is None or s["heading"] == heading]
    refs = [c["ref"] for s in groups for c in s["choices"] if c["label"].startswith(choices)]
    assert len(refs) == len(choices)
    frappe.local.request = Request.from_values(
        method="POST",
        base_url="https://registry.localhost",
        headers={
            "Cookie": "sid=" + frappe.session.sid,
            "X-Frappe-CSRF-Token": screen["csrf"],
            "Idempotency-Key": key,
        },
    )
    view = View()
    return dispatch(view, *view.consume(key, refs))


def lines(screen, heading):
    (section,) = [s for s in screen["sections"] if s["heading"] == heading]
    return section["lines"]


def family():
    account = begin(fixture.DESK_ONLY)
    before = lines(account, "Confirmed appointments")
    assert len(before) == 4
    picker = choose(account, "Choose visits to cancel")
    review = choose(picker, "Review cancellation", ("Alex · ", "Jo · "))
    assert review["heading"] == "Review selected visits"
    after = choose(review, "Confirm cancellation")
    remaining = lines(after, "Confirmed appointments")
    assert remaining == [line for line in before if line.startswith(("Maya · ", "Sam · "))]
    assert len(remaining) == 2
    replay = choose(review, "Confirm cancellation")
    assert lines(replay, "Confirmed appointments") == remaining
    assert "Already saved" in replay["message"]


def resident(db, policy):
    roster = choose(begin(fixture.SETUP_ONLY), "Willow Court")
    assert "3 requests · 45 minutes" in lines(roster, "Residents")
    first, second, third = rounds.dates(policy, "A")
    for label in (f"Choose date · {first}", f"Move {first} to {second}", f"Add date · {third}"):
        dates = choose(roster, "Review dates for Resident A1")
        review = choose(dates, label)
        roster = choose(review, "Confirm request date")
    assert "4 requests · 60 minutes" in lines(roster, "Residents")
    active = db.get("needs", "A")
    assert {item["day"] for item in active.values() if item["resident"] == "A1"} == {str(second), str(third)}


def staff(db, policy):
    account = begin(fixture.REGISTRAR)
    if not db.get("needs", "C"):
        roster = choose(account, "Pine Lodge")
        submitted = choose(roster, "Request three weekly rounds", ("Resident C1", "Resident C2"))
        account = choose(submitted, "My Accounts")
    plan = choose(account, "Plan rounds")
    assert "4 requests · 60 minutes" in lines(plan, "Willow Court")
    before = db.get("needs", "C")
    review = choose(plan, "Review Friday coverage · Pine Lodge")
    assert any("0 pending after confirmation" in line for line in lines(review, "Pine Lodge"))
    result = choose(review, "Confirm Friday coverage · Pine Lodge")
    assert "0 pending" in lines(result, "Pine Lodge")
    assert all(db.get("coverage", ["C", str(day)]) for day in rounds.dates(policy, "C"))
    assert db.get("needs", "C") == before


def snapshot(db, policy):
    rows = frappe.db.get_values(
        desk.APPOINTMENT,
        {"registry_practice": db.practice},
        ("name", "stage", "events"),
        order_by="name asc",
        for_update=True,
    )
    coverage = [db.get("coverage", ["C", str(day)]) for day in rounds.dates(policy, "C")]
    return rows, coverage, db.get("needs", "A"), db.get("needs", "C"), db.get("counter", "calendar")


def main():
    if not __debug__ or fixture.SITE != "registry.localhost":
        raise RuntimeError("Requires assertions and the disposable site.")
    frappe.init(site=fixture.SITE, sites_path=os.getcwd())
    frappe.connect()
    try:
        fixture.require_disposable_site(frappe)
        frappe.db.before_commit.add(prohibit_commit)
        db = Store()
        policy = db.get("policy", "active")
        if db.practice != json.loads(fixture.BOUND_SCOPE_FILE.read_text())["practice_id"]:
            raise frappe.PermissionError
        original = snapshot(db, policy)
        family()
        changed = snapshot(db, policy)[0]
        assert len(changed) == len(original[0])
        assert (
            sum(row[1] == "cancelled" for row in changed)
            == sum(row[1] == "cancelled" for row in original[0]) + 2
        )
        resident(db, policy)
        staff(db, policy)
        assert snapshot(db, policy)[0] == changed
        frappe.db.rollback()
        assert snapshot(Store(), policy) == original
        print("PASS selective cancellation and replay, resident dates, Friday coverage and rollback")
    finally:
        frappe.db.rollback()
        frappe.destroy()


if __name__ == "__main__":
    main()
