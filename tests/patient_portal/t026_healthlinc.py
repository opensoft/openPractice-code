"""Count signed-out HealthLinc artifacts only in the disposable T026 bench."""

import json
from pathlib import Path

import frappe


def snapshot():
    root = Path.cwd()
    # This fixed pair is created from scratch by the local registry test harness.
    primary = json.loads((root / "registry.localhost" / "site_config.json").read_text())
    if primary.get("registry_bench_acceptance") != 1:
        raise RuntimeError("Requires the disposable registry acceptance site.")
    frappe.init(site="registry-recovery.localhost", sites_path=str(root))
    try:
        if not frappe.conf.db_name or frappe.conf.db_name == primary["db_name"]:
            raise RuntimeError("The companion requires a separate test database.")
        frappe.connect()
        apps = sorted(frappe.get_installed_apps())
        if apps != ["frappe", "healthlinc"]:
            raise RuntimeError("Expected the dedicated HealthLinc test site.")
        return dict(apps=apps, separate_database=True, users=frappe.db.count("User"),
                    portal_users=frappe.db.count("User", filters={
                        "user_type": "Website User", "name": ["!=", "Guest"]}),
                    drafts=frappe.db.count("HL Intake Draft"),
                    telemetry=frappe.db.count("HL Telemetry Event"))
    finally:
        frappe.destroy()


if __name__ == "__main__":
    data = snapshot()
    if data["portal_users"] or data["drafts"] or data["telemetry"]:
        raise RuntimeError("Expected an unused HealthLinc fixture.")
    print(json.dumps(data))
