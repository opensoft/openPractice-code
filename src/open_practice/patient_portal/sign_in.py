"""Optional Frappe endpoints for Keycloak portal sign-in.

A worker opts in at startup. Each site must separately enable sign-in and
supply a trusted portal_site.controller() that binds this request to its
PortalEntry. No fixture, secret or role assignment is part of these routes.
"""

import os

import frappe

from open_practice.patient_portal.frappe_site import site_binding


CALLBACK = "/api/method/open_practice.patient_portal.sign_in.callback"


def _controller():
    binding = site_binding("open_practice_portal_sign_in")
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
