from html import escape

import frappe
from frappe.sessions import get_csrf_token

from open_practice.frappe_keycloak import configuration, staff_sso_required

from open_practice.frappe_account_signup import ACCESS, PRACTICE, signup_home_page, signup_origin


no_cache = 1


def get_context(context):
    signup_open = bool(signup_origin())
    if not signup_open and not configuration():
        raise frappe.DoesNotExistError
    user = frappe.session.user
    if user == "Guest":
        frappe.local.flags.redirect_location = (
            "/start" if staff_sso_required() else "/login?redirect-to=%2Fmy-practices"
        )
        raise frappe.Redirect
    ids = frappe.get_all(ACCESS, filters={"member": user}, pluck="practice")
    fields = ["name", "legal_entity_name", "office_name"]
    owned = frappe.get_all(PRACTICE, filters={"practice_admin": user}, fields=fields)
    joined = frappe.get_all(PRACTICE, filters={"name": ["in", ids]}, fields=fields) if ids else []
    rows = [{**row, "role": "Owner"} for row in owned] + [{**row, "role": "Provider"} for row in joined]
    selected = frappe.form_dict.get("practice")
    if selected:
        rows = [row for row in rows if row["name"] == selected]
        if not rows:
            raise frappe.PermissionError
    context.practices = rows
    context.signup_open = signup_open
    context.can_create = signup_home_page(user) == "new-practice"
    context.csrf_token = escape(get_csrf_token(), quote=True)
