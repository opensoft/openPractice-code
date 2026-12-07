"""Mint short-lived CI fixture credentials inside the disposable openHR container."""

import os
import secrets
import sys

import frappe


SITE = "openhr.localhost"


def main(stage):
    if os.environ.get("PRACTICELAB_OPENHR_NATIVE_DISPOSABLE") != "1":
        raise RuntimeError("This fixture is for the disposable PracticeLab CI site.")
    accounts = {
        "setup": (("SETUP", "Administrator", None),),
        "actors": (
            ("SERVICE", "t26-service@example.invalid", "OpenPractice Scheduling Integration"),
            ("MANAGER", "t26-manager@example.invalid", "HR Manager"),
        ),
    }[stage]
    os.chdir("sites")
    frappe.init(site=SITE, sites_path=".")
    frappe.connect()
    frappe.set_user("Administrator")
    credentials = []
    try:
        for kind, identity, role in accounts:
            if role:
                frappe.get_doc({
                    "doctype": "User", "email": identity, "first_name": f"Synthetic T26 {kind}",
                    "user_type": "System User", "send_welcome_email": 0, "roles": [{"role": role}],
                }).insert()
            user = frappe.get_doc("User", identity)
            user.api_key = secrets.token_hex(8)
            secret = secrets.token_hex(16)
            user.api_secret = secret
            user.save()
            credentials.extend((f"OPENHR_T26_{kind}_KEY={user.api_key}", f"OPENHR_T26_{kind}_SECRET={secret}"))
        frappe.db.commit()
        print("\n".join(credentials))
    finally:
        frappe.destroy()


if __name__ == "__main__":
    main(sys.argv[1])
