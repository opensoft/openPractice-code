"""PracticeLab homepage and role-based links."""

from html import escape

import frappe
from frappe.sessions import get_csrf_token

from open_practice.frappe_account_signup import ACCESS, PRACTICE, signup_origin
from open_practice.frappe_keycloak import configuration
from open_practice.frappe_practice_onboarding import ROLE as ADMIN_ROLE
from open_practice.frappe_session_desk import ROLE as SCHEDULER_ROLE, enabled


no_cache = 1


def home_page(_user):
    if enabled():
        return "home"
    return None


def get_context(context):
    if not enabled():
        raise frappe.DoesNotExistError
    user = frappe.session.user
    context.csrf_token = escape(get_csrf_token(), quote=True)
    context.signed_in = user != "Guest"
    practice_access = bool(signup_origin() or configuration())
    if not context.signed_in:
        context.can_start = practice_access
        return

    roles = frappe.get_roles(user)
    context.setup = ADMIN_ROLE in roles
    context.has_practice = bool(frappe.db.exists(PRACTICE, {"practice_admin": user}))
    context.my_practices = practice_access and (
        context.setup or context.has_practice or bool(frappe.db.exists(ACCESS, {"member": user}))
    )
    context.session_desk = SCHEDULER_ROLE in roles
