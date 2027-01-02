"""Link only the disposable walkthrough's synthetic roster and explicit demo permissions."""

import json
import os
import sys
from datetime import date, timedelta
from secrets import token_hex
from uuid import uuid4

import frappe
import frappe.sessions
import registry_bench_acceptance as fixture
from changes import begin, prohibit_commit
from werkzeug.wrappers import Request

from open_practice.patient_portal.installed.store import Store
from open_practice.registry import audit, sessions
from open_practice.registry.api import v1

SITES = {"A": ("Willow Court", 3), "B": ("Maple House", 2), "C": ("Pine Lodge", 2)}
RIGHTS = ["view", "schedule", "visits", "cancel"]


def authorize_fixture(db, user, name, sites):
    account = db.get("account", user)
    grants = db.get("grant", user, {})
    forms = account["forms"]
    household = name in ("Maya", "Lea")
    if (
        set(account["sites"]) != set(sites)
        or "ack_sites" in account
        or set(forms) != (set("0123") if household else set())
        or not grants.keys() <= forms.keys()
        or min([account["expires"], *account["sites"].values()]) <= db.now
    ):
        raise frappe.PermissionError
    for ref, form in forms.items():
        if (
            form["name"] != f"Synthetic {name} Person {ref}"
            or form["evidence"] != f"Synthetic evidence {name}{ref}"
            or form["rights"] != RIGHTS
            or form["until"] <= db.now
        ):
            raise frappe.PermissionError
        grant = grants.get(ref)
        if grant:
            if (
                grant["reviewer"] != fixture.REGISTRAR
                or grant["evidence"] != form["evidence"]
                or grant["expires"] != form["until"]
                or grant["rights"] != RIGHTS
            ):
                raise frappe.PermissionError
            grant["rights"].append("move")
        form["rights"].append("move")
    account["ack_sites"] = list(sites)
    db.put("account", user, account)
    if grants:
        db.put("grant", user, grants)


def register_resident(db, office, ref, index):
    frappe.local.request = Request.from_values(
        method="POST",
        base_url="https://registry.localhost",
        headers={
            "Cookie": "sid=" + frappe.session.sid,
            "X-Frappe-CSRF-Token": frappe.session.data.csrf_token,
            "Idempotency-Key": token_hex(24),
        },
    )
    query = dict(
        practice_id=db.practice,
        legal_name={"single": "Synthetic Resident " + ref},
        birth_date=f"1940-01-{index:02d}",
    )
    lookup = v1._search(query, db.practice, uuid4().hex)
    if lookup["items"]:
        raise frappe.PermissionError
    payload = dict(
        **query,
        office_id=office,
        administrative_sex="unknown",
        registration_mode="new_party",
        match_check=lookup["match_check"],
    )
    return v1._register(payload, db.practice, uuid4().hex)["patient_id"]


def link_rosters(db, policy):
    begin(fixture.REGISTRAR)
    patients = set()
    for key, (label, count) in SITES.items():
        site = policy["sites"][key]
        members = site["roster"]
        if site["label"] != label or "location" in site or len(members) != count:
            raise frappe.PermissionError
        for i in range(1, count + 1):
            ref = key + str(i)
            row = members[ref]
            if (
                row["label"] != "Resident " + ref
                or "patient" in row
                or not row["start"] <= db.now < row["until"]
            ):
                raise frappe.PermissionError
            row["patient"] = register_resident(db, policy["office"], ref, len(patients) + 1)
            if row["patient"] in patients:
                raise frappe.PermissionError
            patients.add(row["patient"])
        payload = dict(
            practice_id=db.practice,
            office_id=policy["office"],
            label=label,
            address=f"Synthetic {key} Fixture Lane",
            contract_status="contracted",
        )
        site["location"] = sessions.register_alf_location(payload, db.practice, uuid4().hex)["location_id"]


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
            or set(policy["sites"]) != set(SITES)
        ):
            raise frappe.PermissionError
        if db.get("fixture", "appointments"):
            print("Already enrolled. No changes.")
            return
        if db.get("intake", "pending") or "move_days" in policy:
            raise frappe.PermissionError
        authorize_fixture(db, fixture.DESK_ONLY, "Maya", "AB")
        authorize_fixture(db, fixture.OFFICE_REGISTRAR, "Lea", "")
        authorize_fixture(db, fixture.SETUP_ONLY, "Shift", "A")
        authorize_fixture(db, fixture.REGISTRAR, "Practice", "ABC")
        link_rosters(db, policy)
        day = date.fromisoformat(policy["day"])
        policy["move_days"] = [str(day + timedelta(days=n)) for n in (7, 14)]
        db.put("policy", "active", policy)
        db.put("fixture", "appointments", True)
        db.revise()
        if not check:
            audit.commit_and_anchor(db.practice)
        print("PASS three ALFs, seven synthetic residents, two households", "rollback" if check else "saved")
    finally:
        frappe.db.rollback()
        frappe.destroy()


if __name__ == "__main__":
    if sys.argv[1:] not in ([], ["--check"]):
        raise SystemExit("Use --check to rehearse without saving.")
    main(bool(sys.argv[1:]))
