"""Confirm all three changes in a single rollback-only local practice transaction."""

import json
import os

import frappe
import registry_bench_acceptance as fixture
from changes import begin, choose, lines, prohibit_commit, snapshot

from open_practice import frappe_session_desk as desk
from open_practice.patient_portal.installed.store import Store
from open_practice.registry import sessions


def state(db, policy):
    portal = frappe.db.sql(
        """SELECT kind, ref, value FROM openpractice_portal_records WHERE practice=%s
        ORDER BY kind, ref FOR UPDATE""",
        (db.practice,),
    )
    return snapshot(db, policy), portal


def move(policy):
    home = begin(fixture.DESK_ONLY)
    before = lines(home, "Confirmed appointments")
    picker = choose(home, "Choose visits to move")
    review = choose(picker, "Review new times", ("Alex ", "Jo "))
    assert review["heading"] == "Review replacement appointments"
    after = choose(review, "Confirm move")
    assert after["message"] == "Moved 2 appointments."
    visits = lines(after, "Confirmed appointments")
    assert len(visits) == len(before) == 4
    unchanged = [line for line in before if line.startswith(("Maya ", "Sam "))]
    assert len(unchanged) == 2 and set(before) & set(visits) == set(unchanged)
    later = [line for line in visits if policy["move_days"][0] in line]
    assert len(later) == 2 and all(any(slot in line for line in later) for slot in ("09:00", "09:20"))
    replay = choose(review, "Confirm move")
    assert "Already saved" in replay["message"] and lines(replay, "Confirmed appointments") == visits


def provider_calendar(db, policy):
    for slot, available in (
        ("12:45", True),
        ("13:00", False),
        ("14:30", False),
        ("15:55", False),
        ("16:00", True),
    ):
        proposal = dict(
            registry_practice=db.practice,
            registry_provider=policy["provider"],
            registry_patient=None,
            day=policy["day"],
            slot=slot,
        )
        assert sessions.capacity_available(frappe.db, proposal) == available


def book(db, policy):
    account = begin(fixture.REGISTRAR)
    plan = choose(account, "Plan rounds")
    review = choose(plan, "Review visits · Willow Court")
    assert review["heading"] == "Review rounds visits" and not db.get("bookings", "A")
    confirm = "Confirm visits · Willow Court"
    after = choose(review, confirm)
    assert after["message"] == "Booked 3 visits for Willow Court."
    assert "Already saved" in choose(review, confirm)["message"]
    booked = db.get("bookings", "A")
    assert booked.keys() == db.get("needs", "A").keys()
    assert not db.get("bookings", "B") and not db.get("bookings", "C")
    assert sorted(item["slot"] for item in booked.values()) == ["13:20", "13:35", "13:50"]
    for row in booked.values():
        assert (
            frappe.db.get_value(
                desk.APPOINTMENT,
                dict(
                    name=row["name"],
                    registry_patient=row["patient"],
                    registry_provider=policy["provider"],
                    location=policy["sites"]["A"]["location"],
                    day=policy["day"],
                    slot=row["slot"],
                    stage="scheduled",
                ),
                "name",
                for_update=True,
            )
            == row["name"]
        )
    provider_calendar(db, policy)


def acknowledge():
    roster = choose(begin(fixture.SETUP_ONLY), "Willow Court")
    assert not any(s["heading"] == "Awaiting review" for s in roster["sections"])
    day = next(s for s in roster["sections"] if s["heading"] == "Upcoming visits")
    assert len(day["choices"]) == 3
    review = choose(
        roster, "Review acknowledgment", ("Resident A1 ", "Resident A3 "), heading="Upcoming visits"
    )
    assert review["heading"] == "Review selected visits"
    result = choose(review, "Confirm acknowledgment")
    assert result["message"] == "Acknowledged 2 visits."
    assert "Already saved" in choose(review, "Confirm acknowledgment")["message"]
    other = choose(begin(fixture.DESK_ONLY), "Willow Court")
    acknowledged = [line for line in lines(other, "Upcoming visits") if line.endswith("Acknowledged")]
    assert len(acknowledged) == 2 and all(
        line.startswith(("Resident A1 ", "Resident A3 ")) for line in acknowledged
    )
    pending = next(s for s in other["sections"] if s["heading"] == "Upcoming visits")["choices"]
    assert len(pending) == 1 and pending[0]["label"].startswith("Resident A2 ")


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
        move(policy)
        book(db, policy)
        booked = snapshot(db, policy)
        assert len(booked[0]) == len(original[0][0]) + 5
        assert booked[1:4] == original[0][1:4]
        acknowledge()
        assert snapshot(db, policy) == booked
        frappe.db.rollback()
        assert state(Store(), policy) == original
        print(
            "PASS consecutive move, three rounds visits, protected shift, two receipts, replays and rollback"
        )
    finally:
        frappe.db.rollback()
        frappe.destroy()


if __name__ == "__main__":
    main()
