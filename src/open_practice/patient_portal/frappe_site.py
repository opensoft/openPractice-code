"""Resolve the current site's trusted portal controllers on each request."""

from importlib import import_module

import frappe


PORTAL_CALLBACK = "/api/method/open_practice.patient_portal.sign_in.callback"


def site_binding(setting):
    if frappe.conf.get(setting) != 1 or not frappe.request.is_secure:
        raise frappe.DoesNotExistError

    # Existing bundled sites need no setting. A selected host must be installed
    # on this site and present on this bench. Never fall back to another app.
    app = frappe.conf.get("open_practice_portal_host_app", "open_practice")
    if (not isinstance(app, str) or not app.isascii() or not app.isidentifier()
            or app not in frappe.get_installed_apps(_ensure_on_bench=True)):
        raise frappe.DoesNotExistError
    name = f"{app}.portal_site"
    try:
        return import_module(name)
    except ModuleNotFoundError as exc:
        if exc.name not in (name, app):
            raise
        raise frappe.DoesNotExistError from None
