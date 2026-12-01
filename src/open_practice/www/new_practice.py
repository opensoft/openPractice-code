from html import escape

import frappe
from frappe.sessions import get_csrf_token

from open_practice.frappe_practice_onboarding import require_admin, self_service_creator
from open_practice.frappe_account_signup import signup_origin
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
    context.staffing_qa = bool(staffing_qa_settings())
    context.practice_access = bool(signup_origin())
    context.self_service = self_service_creator(frappe.session.user)
    context.csrf_token = escape(get_csrf_token(), quote=True)
