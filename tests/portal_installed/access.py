"""Issue independent disposable user passwords to a local, private output file."""

import fcntl
import json
import os
from pathlib import Path
from secrets import token_urlsafe
from tempfile import TemporaryDirectory

import frappe
import registry_bench_acceptance as fixture
from frappe.utils.password import update_password

from open_practice.patient_portal.installed.store import Store


def issue():
    output = Path("/home/frappe/portal-access.json")
    # The database lock ends at commit. Keep a lock through publication too.
    directory = os.open(output.parent, os.O_DIRECTORY | os.O_RDONLY)
    try:
        fcntl.flock(directory, fcntl.LOCK_EX)
        _issue_locked(output)
    finally:
        os.close(directory)


def _issue_locked(output):
    frappe.init(site=fixture.SITE, sites_path=os.getcwd())
    frappe.connect()
    try:
        fixture.require_disposable_site(frappe)
        db = Store()
        # Write only inside the private development instance. Never echo credentials.
        if os.path.lexists(output):
            raise FileExistsError(output)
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
        with TemporaryDirectory(dir=output.parent) as private:
            staged = Path(private) / "credentials"
            with os.fdopen(os.open(staged, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "w") as stream:
                json.dump(result, stream, indent=2)
                stream.flush()
                os.fsync(stream.fileno())
            frappe.db.commit()
            # Publish atomically only after commit, without replacing an existing file.
            os.link(staged, output)
        print("Issued four synthetic logins for the local portal.")
    finally:
        frappe.destroy()


if __name__ == "__main__":
    issue()
