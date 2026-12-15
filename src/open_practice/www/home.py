"""PracticeLab homepage and role-based links."""

from html import escape

import frappe
from frappe.sessions import get_csrf_token

from open_practice.frappe_account_signup import signup_origin
from open_practice.frappe_keycloak import configuration
from open_practice.frappe_practice_onboarding import ROLE as ADMIN_ROLE
from open_practice.frappe_session_desk import ROLE as SCHEDULER_ROLE, enabled
from open_practice.www.my_practices import visible_practices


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
    context.practices = visible_practices(user)
    requested = frappe.form_dict.get("practice")
    if requested:
        context.practice = next((row for row in context.practices if row["name"] == requested), None)
        if context.practice is None:
            raise frappe.PermissionError
    else:
        context.practice = context.practices[0] if context.practices else None
    context.account_name = frappe.get_cached_value("User", user, "full_name") or "Account"
    context.can_setup = ADMIN_ROLE in roles
    if context.practice and context.can_setup:
        from open_practice.openchart_setup import dashboard

        context.chart_setup = dashboard(context.practice)
    if context.practice:
        from open_practice.openchart_provider import available

        context.can_open_chart = available(context.practice["name"])
    context.my_practices = practice_access and bool(context.practices)
    context.session_desk = SCHEDULER_ROLE in roles
