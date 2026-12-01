from html import escape

import frappe
from frappe.sessions import get_csrf_token

from open_practice.frappe_keycloak import staff_sso_required

from open_practice.frappe_staffing_qa import _require
from open_practice.frappe_session_desk import enabled


no_cache = 1


def get_context(context):
    if not enabled():
        raise frappe.DoesNotExistError
    if frappe.session.user == "Guest":
        frappe.local.flags.redirect_location = (
            "/start" if staff_sso_required() else "/login?redirect-to=%2Fstaffing-qa"
        )
        raise frappe.Redirect
    _require()
    context.no_cache = 1
    context.csrf_token = escape(get_csrf_token(), quote=True)
