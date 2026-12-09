from html import escape

import frappe
from frappe.sessions import get_csrf_token

from open_practice.frappe_keycloak import configuration
from open_practice.frappe_practice_onboarding import verified_practice_email

from open_practice.frappe_account_signup import ACCESS, PRACTICE, signup_home_page, signup_origin


no_cache = 1


def visible_practices(user):
    fields = ["name", "legal_entity_name", "office_name", "practice_type", "openhr_company"]
    owned = frappe.get_all(PRACTICE, filters={"practice_admin": user}, fields=fields)
    ids = set(frappe.get_all(ACCESS, filters={"member": user}, pluck="practice"))
    ids.difference_update(row["name"] for row in owned)
    joined = frappe.get_all(PRACTICE, filters={"name": ["in", sorted(ids)]}, fields=fields) if ids else []
    return [{**row, "role": "Owner"} for row in owned] + [{**row, "role": "Provider"} for row in joined]


def get_context(context):
    signup_open = bool(signup_origin())
    if not signup_open and not configuration():
        raise frappe.DoesNotExistError
    user = frappe.session.user
    if user == "Guest":
        frappe.local.flags.redirect_location = (
            "/start" if configuration() else "/login?redirect-to=%2Fmy-practices"
        )
        raise frappe.Redirect
    rows = visible_practices(user)
    selected = frappe.form_dict.get("practice")
    if selected:
        rows = [row for row in rows if row["name"] == selected]
        if not rows:
            raise frappe.PermissionError
    context.practices = rows
    context.signup_open = signup_open
    context.verified_email = bool(verified_practice_email())
    context.can_create = signup_home_page(user) == "new-practice"
    context.csrf_token = escape(get_csrf_token(), quote=True)
