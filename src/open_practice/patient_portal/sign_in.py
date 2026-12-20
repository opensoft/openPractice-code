"""Optional Frappe endpoints for Keycloak portal sign-in.

A worker opts in at startup. Each site must separately enable sign-in and
supply a trusted portal_site.controller() that binds this request to its
PortalEntry. No fixture, secret or role assignment is part of these routes.
"""

from importlib import import_module
import os

import frappe


CALLBACK = "/api/method/open_practice.patient_portal.sign_in.callback"


def _controller():
    if frappe.conf.get("open_practice_portal_sign_in") != 1 or not frappe.request.is_secure:
        raise frappe.DoesNotExistError
    try:
        binding = import_module("open_practice.portal_site")
    except ModuleNotFoundError as exc:
        if exc.name != "open_practice.portal_site":
            raise
        raise frappe.DoesNotExistError from None
    controller = binding.controller()
    if (controller.login.origin != "https://" + frappe.request.host
            or controller.login.callback != CALLBACK):
        raise frappe.DoesNotExistError
    return controller


if os.environ.get("OPEN_PRACTICE_PORTAL_SIGN_IN") == "1":
    @frappe.whitelist(allow_guest=True, methods=["GET"])
    def entry():
        return _controller().entry()

    @frappe.whitelist(allow_guest=True, methods=["GET"])
    def begin():
        return _controller().begin()

    @frappe.whitelist(allow_guest=True, methods=["GET"])
    def callback(state=None, code=None, error=None, **kwargs):
        return _controller().callback(state, code, error)
