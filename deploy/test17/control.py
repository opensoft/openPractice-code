"""Out-of-band test fixture operations. This module is never installed as an API."""

import json
import sys
from hashlib import sha256
from pathlib import Path

import frappe

from open_practice.frappe_account_signup import ACCESS
from open_practice.staff_oidc import HOME, config, key
from open_practice.staff_sso import Binding

cfg = json.loads(Path("/home/frappe/.test17/fixture-ids.json").read_text())
fixture = Path("/home/frappe/.test17/test17-before.json")
practice = "practice.test"
doctor = "doctor@home.example.org"
appointment = "OpenPractice Desk Appointment"
command = sys.argv[1]


def init(site):
    frappe.init(site)
    frappe.connect()
    frappe.set_user("Administrator")
    assert frappe.conf.staff_sso_pilot["issuer"] == HOME
    assert frappe.conf.host_name == "https://" + site + ":8000"


def membership(add):
    where = dict(practice="north", member=doctor)
    if add and not frappe.db.exists(ACCESS, where):
        frappe.get_doc(dict(doctype=ACCESS, **where, email=doctor)).insert(ignore_permissions=True)
    if not add:
        frappe.db.delete(ACCESS, where)
    frappe.db.commit()
    assert bool(frappe.db.exists(ACCESS, where)) == add


def matrix():
    result = {}
    for k in ["north", "south", "practice"]:
        init(k + ".test")
        users = (
            ["clinician@" + k + ".example.org"]
            if k != "practice"
            else [u + "@home.example.org" for u in cfg["home_ids"]]
        )
        result[k] = dict(
            users={u: sorted(frappe.get_roles(u)) for u in users},
            count=frappe.db.count("User"),
            enabled=[frappe.db.get_value("User", u, "enabled") for u in users],
        )
        if k == "practice":

            def records(dt, fields):
                return sorted([list(r) for r in frappe.get_all(dt, fields=fields, as_list=True)])

            result[k].update(
                bindings=records("OpenPractice Identity", ["name", "local_user"]),
                members=records(ACCESS, ["member", "practice"]),
                owners=records("OpenPractice Practice Setup", ["practice_admin", "name"]),
                appointments=records(appointment, ["name", "day", "slot", "stage", "roster", "events"]),
            )
        frappe.destroy()
    return json.dumps(result, sort_keys=True, default=str)


if command in ("baseline", "compare"):
    if command == "baseline":
        init(practice)
        if not frappe.db.count(appointment):
            frappe.get_doc(
                dict(
                    doctype=appointment,
                    patient="demo-01",
                    mode="individual",
                    location="clinic",
                    day="2027-01-14",
                    slot="09:00",
                    roster='["demo-01"]',
                    events='[{"decision":"scheduled"}]',
                    stage="scheduled",
                )
            ).insert(ignore_permissions=True)
            frappe.db.commit()
        assert frappe.db.count(appointment) > 0
        frappe.destroy()
    snapshot = matrix()
    if command == "baseline":
        fixture.write_text(snapshot)
    else:
        assert snapshot == fixture.read_text(), "Local role, account or record drift"
    print(
        "Verified synthetic accounts, memberships, permissions and history",
        sha256(snapshot.encode()).hexdigest()[:12],
    )
    sys.exit(0)

init(practice)
if command == "permissions":
    assert (
        set(cfg) == {"home_ids", "partner_ids"} and not Path("/home/frappe/.test17/config.json").exists()
    )
    pilot = config()
    assert set(pilot["members"]) == set(cfg["home_ids"].values())
    channels = set()
    for site in ("north", "south"):
        chart = json.loads(Path(site + ".test/site_config.json").read_text())["staff_sso_pilot"]
        assert chart["client"] == chart["practice"] == site
        assert "binding" not in chart and "broker" not in chart
        assert chart["channel"] == pilot["charts"][site]["channel"] and chart["channel"]
        channels.add(chart["channel"])
    assert len(channels) == 2
    for sub in cfg["home_ids"].values():
        client = Binding(config(), sub)
        access = client.call("")["access"]
        assert access["manage"] and access["view"]
        assert not any(access.get(k) for k in ("mapRoles", "impersonate", "manageGroupMembership"))
        assert isinstance(client.call("/sessions"), list)
        assert any(item["type"] == "password" for item in client.call("/credentials"))
        assert client.linked() is None
    print("Verified effective rights, recovery paths and empty bindings after setup removal")
elif command == "permissions-revoked":
    from open_practice.staff_sso import provider

    assert not provider(doctor, "north") and provider(doctor, "south")
    print("Only the South grant remains")
elif command == "disable":
    for site in ("practice", "north", "south"):
        f = Path(site + ".test") / "site_config.json"
        data = json.loads(f.read_text())
        data.pop("staff_sso_pilot")
        for field in (
            "open_practice_keycloak",
            "open_practice_keycloak_client",
            "open_practice_keycloak_issuer",
            "open_practice_keycloak_secret",
            "open_practice_staff_sso_only",
        ):
            data.pop(field, None)
        f.write_text(json.dumps(data))
elif command in ("revoke", "restore"):
    membership(command == "restore")
elif command in ("no-fallback", "fallback"):
    f = Path(practice) / "site_config.json"
    data = json.loads(f.read_text())
    data["staff_sso_pilot"]["recovery"] = command == "fallback"
    f.write_text(json.dumps(data))
elif command in ("expire-attempt", "expire-session"):
    kind = "pending" if command == "expire-attempt" else "session"
    prefix = key(kind, "")[:-64]
    found = list(frappe.cache.scan_iter(match=prefix + b"*"))
    assert found
    for marker in found:
        frappe.cache.expire(marker, 1)
elif command in ("clear", "linked", "unlinked"):
    for who, sub in cfg["home_ids"].items():
        service = Binding(config(), sub)
        remote = service.linked()
        if command == "clear":
            if remote:
                service.disconnect(remote, True)
            else:
                service.end()
        elif command == "linked":
            assert remote == (cfg["partner_ids"][who] if who != "other" else None)
        else:
            assert not remote
    print("Verified authoritative realm state", command)
else:
    raise ValueError("Unsupported fixture operation")
frappe.destroy()
