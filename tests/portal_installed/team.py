"""Installed calendar and permission checks on an isolated, rollback-only fixture."""

import json
import os
from collections import Counter

import frappe
import registry_bench_acceptance as fixture
from appointments import state
from capacity import FACILITY, SECOND
from changes import begin, choose, lines, prohibit_commit

from open_practice import frappe_session_desk as desk
from open_practice.patient_portal.installed import rounds
from open_practice.patient_portal.installed.store import Store
from open_practice.registry import sessions


def buttons(screen):
    return [action["label"] for group in screen["sections"] for action in group["actions"]]


def alternate(screen, day):
    (action,) = [b for b in buttons(screen) if b.startswith(f"Review · {day} · ")]
    return choose(screen, action)


def household(policy):
    first, later = policy["move_days"]
    picker = choose(begin(fixture.DESK_ONLY), "Choose visits to move")
    review = choose(picker, "Review new times", ("Alex ", "Jo "))
    assert review["heading"] == "Review replacement appointments"
    selected = alternate(review, later)
    moved = choose(selected, "Confirm move")
    visits = lines(moved, "Confirmed appointments")
    assert len(visits) == 4 and sum(later in s for s in visits) == 2
    assert not any(first in s for s in visits)
    assert all(policy["day"] in s for s in visits if s.startswith(("Maya ", "Sam ")))
    picker = choose(moved, "Schedule family")
    offered = choose(picker, "Find appointments", ("Maya ", "Sam "))
    selected = alternate(offered, later)
    assert any("09:40" in s for s in lines(selected, later))
    done = choose(selected, "Confirm appointments")
    assert sum(later in s for s in lines(done, "Confirmed appointments")) == 4
    assert "Already saved" in choose(selected, "Confirm appointments")["message"]


def published(db, policy):
    day = policy["day"]
    companion = choose(begin(fixture.DESK_ONLY), "Willow Court")
    assert not any(b.startswith("Review fixed shift") for b in buttons(companion))
    staff = choose(begin(fixture.REGISTRAR), "Plan rounds")
    prior = choose(staff, "Review visits · Willow Court")
    staff_session = frappe.session.sid
    home = begin(fixture.SETUP_ONLY)
    assert "Plan rounds" not in buttons(home) and FACILITY not in buttons(home)
    roster = choose(home, "Willow Court")
    review = choose(roster, f"Review fixed shift · {day}")
    assert review["heading"] == "Review fixed shift"
    assert not db.get("bookings", "A")
    assert not any("Clinician" in line for line in lines(review, "Willow Court"))
    confirm = f"Confirm fixed shift · {day}"
    booked = choose(review, confirm)
    assert booked["message"] == "Booked 3 visits for Willow Court."
    assert len(db.get("bookings", "A")) == 3
    assert any(s["heading"] == "Upcoming visits" for s in booked["sections"])
    assert "Already saved" in choose(review, confirm)["message"]
    original = db.get("bookings", "A")
    # The staff proposal from the other login cannot spend the same shift.
    begin(fixture.REGISTRAR)
    frappe.session.sid = staff_session
    frappe.session.data.csrf_token = prior["csrf"]
    try:
        choose(prior, "Confirm visits · Willow Court")
    except frappe.PermissionError:
        pass
    else:
        raise AssertionError("A stale competing booking was accepted")
    assert db.get("bookings", "A") == original


def parallel(db, policy):
    day = str(rounds.dates(policy, "D")[0])
    plan = choose(begin(fixture.REGISTRAR), "Plan rounds")
    review = choose(plan, "Review visits · " + FACILITY)
    details = lines(review, FACILITY)
    assert f"{day} · 2 eligible · 2 used" in details
    assert "4 to book · 1 still pending" in details
    assert not db.get("bookings", "D")
    confirm = "Confirm visits · " + FACILITY
    result = choose(review, confirm)
    assert result["message"] == "Booked 4 visits for Cedar Grove."
    assert lines(result, FACILITY)[0].startswith("1 request ")
    booked = db.get("bookings", "D")
    assert len(booked) == 4 and len(db.get("needs", "D")) == 5
    assert len({b["resident"] for b in booked.values()}) == 4
    assert Counter(b["provider"] for b in booked.values()) == {fixture.RENDERER: 2, SECOND: 2}
    for provider in (fixture.RENDERER, SECOND):
        slots = sorted(b["slot"] for b in booked.values() if b["provider"] == provider)
        assert slots == ["13:20", "13:35"]
        assert db.get("round_shifts", [provider, day]) == [{"site": "D", "start": 780, "end": 845}]
        for slot, expected in (("12:45", True), ("13:00", False), ("13:55", False), ("14:05", True)):
            proposal = {
                "registry_practice": db.practice,
                "registry_provider": provider,
                "registry_patient": None,
                "day": day,
                "slot": slot,
            }
            assert sessions.capacity_available(frappe.db, proposal) == expected
    for item in booked.values():
        filters = {
            "name": item["name"],
            "registry_practice": db.practice,
            "registry_provider": item["provider"],
            "registry_patient": item["patient"],
            "day": day,
            "slot": item["slot"],
            "stage": "scheduled",
        }
        assert frappe.db.get_value(desk.APPOINTMENT, filters, "name", for_update=True) == item["name"]
    assert "Already saved" in choose(review, confirm)["message"]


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
        original = state(db, policy)
        household(policy)
        published(db, policy)
        parallel(db, policy)
        frappe.db.rollback()
        assert state(Store(), policy) == original
        print(
            "PASS alternate family dates, fixed booking, competing review, parallel visits and overflow, rollback"
        )
    finally:
        frappe.db.rollback()
        frappe.destroy()


if __name__ == "__main__":
    main()
