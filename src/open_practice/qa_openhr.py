"""Private subprocess entry point for the native openHR QA fixture."""

import json
import re
import sys

import frappe
from frappe.utils.password import get_decrypted_password

from open_practice.openhr_adapter import FrappeClient
from open_practice.qa_staffing_bookings import procedure_demand
from open_practice.tests.test_openhr_native import OpenHRNativeSiteAcceptanceTest


QA_HR_SITE = "openhr.practicelab.internal"
QA_BACKEND = "http://practicelab-backend:8000"


def main():
    values = json.load(sys.stdin)
    interval = procedure_demand(values["bookings"])
    frappe.init(site=QA_HR_SITE, sites_path=".")
    frappe.connect()
    try:
        if "openhr_ext" not in frappe.get_installed_apps() or not frappe.db.exists("Company", values["company"]):
            raise RuntimeError("The native QA Company or staffing companion is unavailable.")
        clients = []
        for role in ("service", "manager", "setup"):
            email = values["actors"][role]
            # Older QA sites have existing .invalid actors. This lookup never creates users.
            if not re.fullmatch(rf"qa-staffing-{role}-[a-zA-Z0-9_-]+@example\.(org|invalid)", email):
                raise RuntimeError("Unexpected native QA actor.")
            user = frappe.get_doc("User", email)
            if not user.enabled:
                raise RuntimeError("A native openHR QA actor is disabled.")
            secret = get_decrypted_password("User", email, "api_secret")
            clients.append(FrappeClient(QA_BACKEND, user.api_key, secret, site_name=QA_HR_SITE,
                                       timeout=12, allow_practicelab_qa=True))
    finally:
        frappe.destroy()

    record = OpenHRNativeSiteAcceptanceTest().run_scenario(
        *clients, company_name=values["company"], contracts_dir=values["contracts"],
        progress=lambda **values: print(json.dumps(values), flush=True),
        interval=interval,
    )
    print(json.dumps(record), flush=True)


if __name__ == "__main__":
    main()
