from html import escape
from uuid import uuid4

import frappe
from frappe.sessions import get_csrf_token

from open_practice.frappe_practice_onboarding import (
    DOCTYPE, ROLE, _draft, require_admin, self_service_creator, synthetic_npis_enabled, verified_practice_email,
)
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
    practice = frappe.form_dict.get("practice")
    if practice:
        _draft(practice)
    context.practice = practice
    verified = bool(verified_practice_email())
    context.self_service = self_service_creator(user) or ROLE not in frappe.get_roles(user)
    owns_practice = frappe.db.exists(DOCTYPE, {"practice_admin": user})
    creating = not practice and frappe.form_dict.get("setup") == "1" and verified
    context.setup_wizard = creating or (
        not practice and not owns_practice
        and (frappe.form_dict.get("setup") == "1" or (domain_signup_enabled() and context.self_service))
    )
    context.setup_id = uuid4().hex if creating else None
    context.csrf_token = escape(get_csrf_token(), quote=True)
