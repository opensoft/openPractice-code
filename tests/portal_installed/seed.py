"""Only for the fresh registry acceptance runner. No externally supplied identities."""

import json
import os
import time
from datetime import date, timedelta

import frappe
import registry_bench_acceptance as fixture

from open_practice.patient_portal.installed.store import Store, provision
from open_practice.registry import sessions


def setup():
    frappe.init(site=fixture.SITE, sites_path=os.getcwd())
    frappe.connect()
    fixture.require_disposable_site(frappe)
    if not __debug__ or fixture.SITE != "registry.localhost":
        raise frappe.PermissionError
    scope = json.loads(fixture.BOUND_SCOPE_FILE.read_text())
    if frappe.conf.open_practice_flutter_portal != scope["practice_id"]:
        raise frappe.PermissionError
    provision()
    db = Store()
    if db.get("policy", "active"):
        raise frappe.PermissionError
    if not frappe.db.get_value("Registry Practice", scope["practice_id"], "time_zone", for_update=True):
        frappe.db.set_value("Registry Practice", scope["practice_id"], "time_zone", "America/Denver")
    office = scope["office_id"]
    (clinic,) = [row.location_id for row in sessions._location_rows(office) if row.kind == "clinic"]
    expiry = int(time.time()) + 35 * 86400
    sites = {}
    for key, name, count in (("A", "Willow Court", 3), ("B", "Maple House", 2), ("C", "Pine Lodge", 2)):
        sites[key] = dict(
            label=name,
            roster={
                f"{key}{i}": dict(label=f"Resident {key}{i}", start=db.now - 600, until=expiry, minutes=15)
                for i in range(1, count + 1)
            },
        )
    today = date.today()
    week = today + timedelta(days=7 - today.weekday())
    for key, offset, minutes in (("A", 0, 180), ("B", 2, 120), ("C", 4, 120)):
        sites[key]["capacity"] = [
            dict(
                day=offset,
                provider=fixture.RENDERER,
                start=780,
                minutes=minutes,
                mode="on-demand" if offset == 4 else "fixed",
                confirmed=offset != 4,
                outbound=15,
                inbound=15,
                setup=5,
            )
        ]
    db.put(
        "policy",
        "active",
        dict(
            office=office,
            clinic=clinic,
            provider=fixture.RENDERER,
            sites=sites,
            day=week.isoformat(),
            start=540,
            end=720,
            week=week.isoformat(),
        ),
    )
    for user, name in (
        (fixture.DESK_ONLY, "Maya"),
        (fixture.OFFICE_REGISTRAR, "Lea"),
        (fixture.REGISTRAR, "Practice"),
        (fixture.SETUP_ONLY, "Shift"),
    ):
        staff = user == fixture.REGISTRAR
        if not frappe.db.get_value("User", user, "enabled"):
            raise frappe.PermissionError
        forms = {}
        if name in {"Maya", "Lea"}:
            for i, (label, dob) in enumerate(
                zip((name, "Alex", "Sam", "Jo"), ("1984-12-05", "2011-04-11", "2014-07-08", "2017-05-10"))
            ):
                forms[str(i)] = dict(
                    label=label,
                    name="Synthetic " + name + " Person " + str(i),
                    dob=dob,
                    relationship="child" if i else "self",
                    until=expiry,
                    evidence="Synthetic evidence " + name + str(i),
                    minutes=20 if i else 30,
                    rights=["view", "schedule", "visits", "cancel"],
                )
        allowed = {"Maya": "AB", "Lea": "", "Practice": "ABC", "Shift": "A"}[name]
        db.put(
            "account",
            user,
            dict(
                expires=expiry,
                forms=forms,
                staff=["review", "plan"] if staff else [],
                sites={key: expiry for key in allowed},
            ),
        )
    frappe.db.commit()
    print("PASS synthetic household forms, three ALFs, named staff and independent practice scope")
    frappe.destroy()


if __name__ == "__main__":
    setup()
