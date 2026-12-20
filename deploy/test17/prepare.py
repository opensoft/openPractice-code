"""Run inside the disposable Frappe container with no externally reachable ports."""

import json
from pathlib import Path
from secrets import token_urlsafe

import frappe
from frappe.installer import _new_site, install_app

cfg = json.loads(Path("/home/frappe/.test17/config.json").read_text())
Path("/home/frappe/.test17/config.json").unlink()
assert set(cfg) == {
    "practice",
    "north",
    "south",
    "broker",
    "binding",
    "admin",
    "db",
    "hospital",
    "home_ids",
    "partner_ids",
}
channels = {site: token_urlsafe(32) for site in ("north", "south")}
sites = ["practice", "north", "south"]
app = "https://practice.test:8000"
common = Path("common_site_config.json")
common.write_text(
    json.dumps(
        dict(
            db_host="db",
            redis_cache="redis://redis:6379/0",
            redis_queue="redis://redis:6379/1",
            redis_socketio="redis://redis:6379/2",
            pause_scheduler=1,
            mute_emails=1,
        )
    )
)
Path("apps.txt").write_text("frappe\nopen_practice\nopen_chart\n")


def site(k):
    frappe.init(site=k + ".test")
    frappe.connect()
    frappe.set_user("Administrator")


def account(user, roles=()):
    if not frappe.db.exists("User", user):
        frappe.get_doc(
            dict(
                doctype="User",
                email=user,
                first_name="Synthetic",
                last_name=user.split("@")[0].title(),
                user_type="Website User",
                enabled=1,
                send_welcome_email=0,
                roles=[{"role": role} for role in roles],
            )
        ).insert(ignore_permissions=True)


def practice():
    from open_practice.frappe_account_signup import ACCESS, PRACTICE
    from open_practice.frappe_keycloak import _bind
    from open_practice.frappe_practice_onboarding import ROLE

    for who in ("staff", "other", "doctor"):
        email = who + "@home.example.org"
        account(email, [ROLE] if who != "doctor" else [])
        _bind(email, issuer, cfg["home_ids"][who])
    for k, who in zip(sites[1:], ("staff", "other")):
        owner = who + "@home.example.org"
        pid = frappe.db.get_value(PRACTICE, {"practice_admin": owner}, "name")
        if not pid:
            pid = (
                frappe.get_doc(
                    dict(
                        doctype=PRACTICE,
                        practice_admin=owner,
                        office_name=k.title(),
                        office_address="100 Synthetic Ave",
                        legal_entity_name=k.title() + " Practice",
                        practice_type="Group",
                        request_id=k + "-test",
                    )
                )
                .insert(ignore_permissions=True, set_name=k)
                .name
            )
        assert pid == k
        provider = "doctor@home.example.org"
        if not frappe.db.exists(ACCESS, {"practice": pid, "member": provider}):
            frappe.get_doc(dict(doctype=ACCESS, practice=pid, email=provider, member=provider)).insert(
                ignore_permissions=True
            )
    frappe.db.commit()


issuer = "https://home.test:8443/realms/home"
for k in sites:
    host = k + ".test"
    if not Path(host).exists():
        frappe.init(host, new_site=True)
        _new_site(
            None,
            host,
            db_root_username="root",
            db_root_password=cfg["db"],
            admin_password=cfg["admin"],
            db_host="db",
            mariadb_user_host_login_scope="%",
        )
        frappe.destroy()
    path = Path(host) / "site_config.json"
    options = json.loads(path.read_text())
    pilot = dict(enabled=1, client=k, issuer=issuer, secret=cfg[k])
    options.update(host_name="https://" + host + ":8000", staff_sso_pilot=pilot, mute_emails=1)
    if k == "practice":
        pilot.update(
            broker=cfg["broker"],
            binding=cfg["binding"],
            members=sorted(cfg["home_ids"].values()),
            recovery=True,
            charts={
                s: dict(
                    client=s,
                    channel=channels[s],
                    subjects={cfg["home_ids"]["doctor"]: cfg["home_ids"]["doctor"]},
                )
                for s in sites[1:]
            },
        )
        options.update(
            open_practice_practicelab=1,
            open_practice_keycloak=1,
            open_practice_keycloak_issuer=issuer,
            open_practice_keycloak_client=k,
            open_practice_keycloak_secret=cfg[k],
            open_practice_staff_sso_only=1,
        )
    else:
        pilot.update(
            practice=k,
            channel=channels[k],
            accounts={cfg["home_ids"]["doctor"]: "clinician@" + k + ".example.org"},
        )
    path.write_text(json.dumps(options))
    site(k)
    install_app("open_practice" if k == "practice" else "open_chart")
    if k == "practice":
        practice()
    else:
        account("clinician@" + k + ".example.org")
    frappe.db.commit()
    frappe.clear_cache()
    from open_practice.staff_oidc import config

    assert config("practice" if k == "practice" else "chart")["client"] == k
    frappe.destroy()
    print("ready", host, flush=True)

# The browser, the setup process and the server each receive different inputs.
Path("/home/frappe/.test17/fixture-ids.json").write_text(
    json.dumps({k: cfg[k] for k in ("home_ids", "partner_ids")})
)
Path("/home/frappe/.test17/hospital-client").write_text(cfg["hospital"])
Path("/home/frappe/.test17/hospital-client").chmod(0o600)
