from html import escape

import frappe
from frappe.sessions import get_csrf_token

from open_practice.frappe_practice_onboarding import DOCTYPE, require_admin, self_service_creator, synthetic_npis_enabled
from open_practice.frappe_account_signup import domain_signup_enabled, signup_origin
from open_practice.frappe_keycloak import configuration
from open_practice.frappe_session_desk import enabled
from open_practice.frappe_staffing_qa import settings as staffing_qa_settings


no_cache = 1


def get_context(context):
    if not enabled():
        raise frappe.DoesNotExistError
    if frappe.session.user == "Guest":
        frappe.local.flags.redirect_location = "/start" if configuration() else "/login?redirect-to=%2Fnew-practice"
        raise frappe.Redirect
    require_admin()
    context.no_cache = 1
    context.synthetic_npis = synthetic_npis_enabled()
    context.staffing_qa = bool(staffing_qa_settings())
    context.practice_access = bool(signup_origin())
    user = frappe.session.user
    context.self_service = self_service_creator(user)
    context.setup_wizard = (
        (frappe.form_dict.get("setup") == "1" or (domain_signup_enabled() and context.self_service))
        and not frappe.db.exists(DOCTYPE, {"practice_admin": user})
    )
    context.csrf_token = escape(get_csrf_token(), quote=True)
