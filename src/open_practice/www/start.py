from html import escape

import frappe
from frappe.sessions import get_csrf_token

from open_practice.frappe_account_signup import signup_home_page, signup_origin
from open_practice.frappe_keycloak import configuration, request_available, staff_sso_required


no_cache = 1


def get_context(context):
    keycloak = bool(configuration())
    signup_open = bool(signup_origin())
    if not keycloak and not signup_open:
        raise frappe.DoesNotExistError
    context.csrf_token = escape(get_csrf_token(), quote=True)
    context.account_username = frappe.session.user
    context.signed_in = context.account_username != "Guest"
    context.fresh_sign_in = frappe.form_dict.get("sign-in") == "1"
    context.sign_in_url = "/start?sign-in=1#work-email" if keycloak else "/login?redirect-to=%2Fstart"
    context.can_create = signup_home_page(frappe.session.user) == "new-practice"
    context.keycloak = keycloak
    context.staff_sso_required = staff_sso_required()
    context.signup_open = signup_open
    context.request_only = (
        keycloak and not context.signed_in and not context.fresh_sign_in and request_available()
    )
    context.access_status = frappe.form_dict.get("access") if context.keycloak else None
