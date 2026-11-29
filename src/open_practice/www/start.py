from html import escape

import frappe
from frappe.sessions import get_csrf_token

from open_practice.frappe_account_signup import signup_origin
from open_practice.frappe_keycloak import configuration, request_available


no_cache = 1


def get_context(context):
    if not signup_origin():
        raise frappe.DoesNotExistError
    context.csrf_token = escape(get_csrf_token(), quote=True)
    context.signed_in = frappe.session.user != "Guest"
    context.keycloak = bool(configuration())
    context.request_only = context.keycloak and not context.signed_in and request_available()
    context.access_status = frappe.form_dict.get("access") if context.keycloak else None
