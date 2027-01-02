"""Add one fixed publication and an isolated two-clinician example to the local walkthrough."""

import json
import os
import sys
from datetime import date
from secrets import token_urlsafe
from types import SimpleNamespace
from uuid import uuid4

import frappe
import registry_bench_acceptance as fixture
from changes import begin, prohibit_commit
from enroll import SITES, register_resident

from open_practice.patient_portal.installed import rounds
from open_practice.patient_portal.installed.store import Store
from open_practice.registry import audit, sessions

SECOND = "synthetic-rounds-clinician"
FACILITY = "Cedar Grove"


def add_clinician(db):
    # A dedicated scheduling resource. No portal account or retained login secret.
    email, party = f"synthetic.{SECOND}@registry.test", SECOND + "-party"
    for kind, key in (("User", email), ("Registry Party", party), ("Registry Roster Binding", SECOND)):
        if frappe.db.get_value(kind, key, "name", for_update=True):
            raise frappe.PermissionError
    fixture.seed_user(frappe, email, token_urlsafe(36))
    fixture.seed_staff_party(frappe, db.practice, party, "Synthetic Rounds Clinician")
    fixture.insert_fixture(
        frappe,
        "Registry Roster Binding",
        SECOND,
        practice=db.practice,
        user=email,
        party_id=party,
        actor_kind="human",
        is_clinician=1,
        active=1,
    )
    if not sessions._clinicians(db.practice, selected=SECOND):
        raise frappe.PermissionError


def add_roster(db, policy, expires):
    begin(fixture.REGISTRAR)
    office = policy["office"]
    roster = {}
    for index in range(1, 6):
        ref = f"D{index}"
        roster[ref] = {
            "patient": register_resident(db, office, ref, 7 + index),
            "label": f"Resident {ref}",
            "start": db.now,
            "until": expires,
            "minutes": 15,
        }
    if len({member["patient"] for member in roster.values()}) != len(roster):
        raise frappe.PermissionError
    location = sessions.register_alf_location(
        {
            "practice_id": db.practice,
            "office_id": office,
            "label": FACILITY,
            "address": "Synthetic D Fixture Lane",
            "contract_status": "contracted",
        },
        db.practice,
        uuid4().hex,
    )
    primary = {
        "provider": fixture.RENDERER,
        "day": 1,
        "start": 780,
        "minutes": 65,
        "mode": "fixed",
        "confirmed": True,
        "outbound": 15,
        "inbound": 15,
        "setup": 5,
    }
    policy["sites"]["D"] = {
        "label": FACILITY,
        "location": location["location_id"],
        "roster": roster,
        "capacity": [primary],
        "additional_providers": [SECOND],
    }
    # Only five dated requests. No bookings, holds or coverage decisions.
    first = rounds.dates(policy, "D")[0].isoformat()
    view = SimpleNamespace(policy=policy)
    demand = {}
    for ref, row in roster.items():
        key = rounds._request_key(view, "D", ref, row, first)
        demand[key] = {
            "resident": ref,
            "admission": row["start"],
            "day": first,
            "minutes": row["minutes"],
            "by": fixture.REGISTRAR,
            "submitted": db.now,
        }
    db.put("needs", "D", demand)


def configure(db, policy):
    staff = db.get("account", fixture.REGISTRAR)
    shift = db.get("account", fixture.SETUP_ONLY)
    willow = policy["sites"]["A"]
    if (
        {k: s["label"] for k, s in policy["sites"].items()} != {k: v[0] for k, v in SITES.items()}
        or set(staff["sites"]) != set(SITES)
        or set(shift["sites"]) != {"A"}
        or shift["staff"]
        or "book_sites" in shift
        or "published_days" in willow
        or db.get("needs", "D") is not None
        or db.get("bookings", "D") is not None
        or not sessions._clinicians(db.practice, selected=fixture.RENDERER)
    ):
        raise frappe.PermissionError
    (window,) = willow["capacity"]
    first = rounds.dates(policy, "A")[0]
    zone = frappe.db.get_value("Registry Practice", db.practice, "time_zone", for_update=True)
    view = SimpleNamespace(policy=policy, zone=zone)
    start, end = rounds.interval(view, "A", first)
    if (
        window["mode"] != "fixed"
        or window["confirmed"] is not True
        or first != date.fromisoformat(policy["day"])
        or start <= db.now
        or end > min(shift["sites"]["A"], shift["expires"], staff["expires"])
    ):
        raise frappe.PermissionError
    add_clinician(db)
    add_roster(db, policy, staff["expires"])
    staff["sites"]["D"] = staff["expires"]
    staff["ack_sites"].append("D")
    db.put("account", fixture.REGISTRAR, staff)
    willow["published_days"] = [first.isoformat()]
    shift["book_sites"] = ["A"]
    db.put("account", fixture.SETUP_ONLY, shift)
    db.put("policy", "active", policy)
    db.put("fixture", "capacity", True)
    db.revise()


def main(check):
    if not __debug__ or fixture.SITE != "registry.localhost":
        raise frappe.PermissionError
    frappe.init(site=fixture.SITE, sites_path=os.getcwd())
    frappe.connect()
    try:
        fixture.require_disposable_site(frappe)
        if check:
            frappe.db.before_commit.add(prohibit_commit)
        db = Store()
        scope = json.loads(fixture.BOUND_SCOPE_FILE.read_text())
        policy = db.get("policy", "active")
        if (
            db.practice != scope["practice_id"]
            or policy["office"] != scope["office_id"]
            or policy["provider"] != fixture.RENDERER
            or db.get("fixture", "appointments") is not True
        ):
            raise frappe.PermissionError
        if db.get("fixture", "capacity"):
            print("Already configured. No changes.")
            return
        configure(db, policy)
        if not check:
            audit.commit_and_anchor(db.practice)
        print("PASS fixed publication and parallel synthetic team", "rollback" if check else "saved")
    finally:
        frappe.db.rollback()
        frappe.destroy()


if __name__ == "__main__":
    if sys.argv[1:] not in ([], ["--check"]):
        raise SystemExit("Use --check to rehearse without saving.")
    main(bool(sys.argv[1:]))
