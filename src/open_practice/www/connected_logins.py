"""User-controlled connection settings, available only in the isolated pilot."""

import frappe
from frappe.sessions import get_csrf_token

from open_practice.staff_oidc import ERRORS, config, read
from open_practice.staff_sso import Binding, account, pending

no_cache = 1


def get_context(context):
    cfg = config()
    context.csrf = get_csrf_token()
    context.user = frappe.session.user
    result = frappe.form_dict.get("result")
    context.notice = (
        "Unable to verify this request. Try your home login or contact support."
        if result == "retry"
        else ""
    )
    if context.user == "Guest":
        if result == "disconnected" and read(
            "disconnect", frappe.request.cookies.get("__Host-staff-disconnected"), once=True
        ):
            context.notice = "Hospital login disconnected."
        return
    try:
        context.linked = bool(Binding(cfg, account()["sub"]).linked())
        if result == "connected" and context.linked:
            context.notice = "Hospital login connected."
        attempt = frappe.form_dict.get("attempt")
        if attempt:
            context.partner = pending(attempt)["label"]
            context.attempt = attempt
    except ERRORS:
        context.failed = True
        context.notice = "Request unavailable or expired. Return to your account and try again."
