"""User-controlled connection settings, available only in the isolated pilot."""

import frappe
from frappe.sessions import get_csrf_token

from open_practice.staff_oidc import ERRORS, config
from open_practice.staff_sso import Binding, account, pending

no_cache = 1


def get_context(context):
    cfg = config()
    context.csrf = get_csrf_token()
    context.user = frappe.session.user
    context.notice = {
        "connected": "Hospital login connected.",
        "disconnected": "Hospital login disconnected.",
        "retry": "Unable to verify this request. Try your home login or contact support.",
    }.get(frappe.form_dict.get("result"), "")
    if context.user == "Guest":
        return
    try:
        context.linked = bool(Binding(cfg, account()["sub"]).linked())
        attempt = frappe.form_dict.get("attempt")
        if attempt:
            context.partner = pending(attempt)["label"]
            context.attempt = attempt
    except ERRORS:
        context.failed = True
        context.notice = "Request unavailable or expired. Return to your account and try again."
