from html import escape

import frappe
from frappe.sessions import get_csrf_token

from open_practice.frappe_account_signup import (
    captcha_config, domain_signup_enabled, registered_signup_practice, signup_home_page, signup_origin,
)
from open_practice.frappe_practice_onboarding import verified_practice_email
from open_practice.frappe_keycloak import configuration, request_available, staff_sso_required


no_cache = 1


def get_context(context):
    keycloak = bool(configuration())
    signup_open = bool(signup_origin())
    if not keycloak and not signup_open:
        raise frappe.DoesNotExistError
    context.csrf_token = escape(get_csrf_token(), quote=True)
    context.signed_in = frappe.session.user != "Guest"
    context.can_create = signup_home_page(frappe.session.user) == "new-practice"
    context.keycloak = keycloak
    context.domain_signup = keycloak and domain_signup_enabled()
    context.staff_sso_required = staff_sso_required()
    context.signup_open = signup_open
    context.fresh_sign_in = frappe.form_dict.get("sign-in") == "1"
    context.request_only = keycloak and not context.signed_in and not context.fresh_sign_in and request_available()
    context.access_status = frappe.form_dict.get("access") if context.keycloak else None
    verified_email = verified_practice_email()
    context.verified_email = bool(verified_email)
    context.domain_hint = bool(verified_email and registered_signup_practice(verified_email))
    if verified_email and (captcha := captcha_config()):
        context.captcha_sitekey = captcha[0]
