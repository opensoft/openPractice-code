"""Separate registrar entry on the disposable T026 site. No practice signup."""

from pathlib import Path

import frappe

from open_practice import portal_site as portal
from open_practice.patient_portal.frappe_entry import PortalEntry
from open_practice.patient_portal.frappe_login import PortalLogin
from open_practice.patient_portal.identity import Keycloak
from open_practice.patient_portal.workflows import require


def admits_registrar(user):
    from open_practice._t026 import fixture

    return portal.split_clients() and user in (
        fixture.bench.REGISTRAR, fixture.bench.RACE_REGISTRAR, "synthetic.other-registrar@registry.test",
    )


LOGIN = PortalLogin(Keycloak(portal.ISSUER, "openpractice-t026-staff"), portal.ORIGIN,
                    "/api/method/open_practice._t026_staff_oidc.callback", admit_user=admits_registrar)


def controller():
    from open_practice import _t026

    portal.check()
    require(portal.split_clients())
    # The ordinary landing resolves the current registry reader and portal duties.
    return PortalEntry(LOGIN, _t026.PATH, Path("/tmp/t026-staff-client").read_text, lambda person: None)


@frappe.whitelist(allow_guest=True, methods=["GET"])
def entry():
    return controller().entry()


@frappe.whitelist(allow_guest=True, methods=["GET"])
def begin():
    return controller().begin()


@frappe.whitelist(allow_guest=True, methods=["GET"])
def callback(state=None, code=None, error=None, **kwargs):
    return controller().callback(state, code, error)
