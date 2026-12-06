"""Serve the registry staff application through the signed-in PracticeLab origin."""

from pathlib import Path

import frappe
from frappe.sessions import get_csrf_token

from open_practice.frappe_session_desk import enabled


no_cache = 1
ASSET_DIR = Path(__file__).resolve().parents[1] / "public" / "registry_staff"


def installed():
    return (ASSET_DIR / "flutter_bootstrap.js").is_file()


def get_context(context):
    if not enabled() or not installed():
        raise frappe.DoesNotExistError
    if frappe.session.user == "Guest":
        frappe.local.flags.redirect_location = "/login?redirect-to=%2Fregistry-staff"
        raise frappe.Redirect
    context.no_cache = 1
    context.registry_csrf = get_csrf_token()
