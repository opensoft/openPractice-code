"""Issue independent disposable user passwords to a local, private output file."""

import json
import os
from pathlib import Path
from secrets import token_urlsafe

import frappe
import registry_bench_acceptance as fixture
from frappe.utils.password import update_password

from open_practice.patient_portal.installed.store import Store


def issue():
    frappe.init(site=fixture.SITE, sites_path=os.getcwd())
    frappe.connect()
    try:
        fixture.require_disposable_site(frappe)
        db = Store()
        # Write only inside the private development instance. Never echo credentials.
        output = Path("/home/frappe/portal-access.json")
        result = {}
        for name, user in (
            ("Maya", fixture.DESK_ONLY),
            ("Lea", fixture.OFFICE_REGISTRAR),
            ("Staff", fixture.REGISTRAR),
            ("Shift", fixture.SETUP_ONLY),
        ):
            if not user.endswith("@registry.test") or not db.get("account", user):
                raise frappe.PermissionError
            password = token_urlsafe(24)
            update_password(user, password, logout_all_sessions=True)
            result[name] = {"email": user, "password": password}
        with os.fdopen(os.open(output, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "w") as stream:
            json.dump(result, stream, indent=2)
        frappe.db.commit()
        print("Issued four synthetic logins for the local portal.")
    finally:
        frappe.destroy()


if __name__ == "__main__":
    issue()
