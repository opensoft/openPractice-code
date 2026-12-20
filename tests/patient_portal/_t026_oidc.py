"""Synthetic portal_site binding. Install only on the disposable T026 site."""

from pathlib import Path

import frappe

import t026_store
from open_practice.patient_portal.frappe_entry import PortalEntry
from open_practice.patient_portal.frappe_login import PortalLogin
from open_practice.patient_portal.identity import Keycloak
from open_practice.patient_portal.sign_in import CALLBACK
from open_practice.patient_portal.workflows import require


ISSUER = ("https://keycloak.test:9444/realms/portal-test" if frappe.conf.get("t026_native_staff") == 1
          else "https://localhost:9444/realms/portal-test")
CLIENT = "openpractice-t026"
ORIGIN = "https://127.0.0.1:8443"
IDP = Keycloak(ISSUER, CLIENT)
SECRET = Path("/tmp/t026-client")
FACILITY = "synthetic.facility@registry.test"


def split_clients():
    return frappe.conf.get("t026_split_clients") == 1


def portal_user(user):
    from open_practice import _t026

    return user in (_t026.PATIENT, _t026.SHARED, FACILITY)


def admits_portal(user):
    return not split_clients() or portal_user(user)


LOGIN = PortalLogin(IDP, ORIGIN, CALLBACK, admit_user=admits_portal)


def check():
    t026_store.check_site()
    require(frappe.conf.get("t026_keycloak") == 1 and frappe.request.host == "127.0.0.1:8443"
            and frappe.request.is_secure)


def principal(user):
    check()
    if split_clients() and not portal_user(user):
        if frappe.conf.get("t026_native_staff") == 1:
            from open_practice.patient_portal.frappe_login import current_native_staff

            return current_native_staff(user)
        from open_practice import _t026_staff_oidc

        return _t026_staff_oidc.LOGIN.current(user)
    return LOGIN.current(user)


def prepare_view(person):
    from open_practice import _t026 as portal

    if frappe.session.user in (portal.PATIENT, portal.SHARED):
        view = portal.opaque()
        context = portal.Context("patient", identity=person, signed_in=True)
        portal.save(context, view, portal.opaque())
        # Only the private bench can stop the view between its write and commit.
        if portal.FAULT.exists() and portal.FAULT.read_text() == "hold-view":
            portal.FAULT.unlink()
            raise portal.Held()
        frappe.local.cookie_manager.set_cookie(portal.COOKIE, view, secure=True, httponly=True,
                                               max_age=portal.TTL, samesite="Lax")


def controller():
    from open_practice import _t026 as portal

    check()
    return PortalEntry(LOGIN, portal.PATH, SECRET.read_text, prepare_view)


def screen_controller():
    from open_practice import _t026

    return _t026.screen_controller()


def invitation_controller():
    from open_practice import _t026

    check()
    return _t026.invitation_controller()
