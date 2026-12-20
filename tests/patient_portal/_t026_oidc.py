"""Private installed T026 login. Copied only to the isolated registry test site."""

from pathlib import Path

import frappe
import jwt
import requests
from werkzeug.wrappers import Response

import t026_store
from open_practice.patient_portal.frappe_login import PortalLogin
from open_practice.patient_portal.identity import Keycloak
from open_practice.patient_portal.workflows import Held, require


ISSUER = "https://localhost:9444/realms/portal-test"
CLIENT = "openpractice-t026"
ORIGIN = "https://127.0.0.1:8443"
IDP = Keycloak(ISSUER, CLIENT)
BEGIN = "/api/method/open_practice._t026_oidc.begin"
CALLBACK = "/api/method/open_practice._t026_oidc.callback"
LOGIN = PortalLogin(IDP, ORIGIN, CALLBACK)
BUTTON = f'<a role="button" href="{BEGIN}">Sign in with Keycloak</a>'
SECRET = Path("/tmp/t026-client")
FACILITY = "synthetic.facility@registry.test"


def check():
    t026_store.check_site()
    require(frappe.conf.get("t026_keycloak") == 1 and frappe.request.host == "127.0.0.1:8443"
            and frappe.request.is_secure)


def principal(user):
    check()
    return LOGIN.current(user)


def redirect(location):
    return Response("", status=303, headers={
        "Location": location, "Cache-Control": "no-store", "Referrer-Policy": "no-referrer",
    })


@frappe.whitelist(allow_guest=True, methods=["GET"])
def entry():
    check()
    return Response('<!doctype html><html lang="en"><meta name="viewport" content="width=device-width">'
                    '<title>Sign in</title><main><h1>openPractice</h1>' + BUTTON + '</main></html>',
                    mimetype="text/html", headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer",
                                                  "Content-Security-Policy": "default-src 'none'; form-action 'self'"})


@frappe.whitelist(allow_guest=True, methods=["GET"])
def begin():
    check()
    return redirect(LOGIN.begin())


@frappe.whitelist(allow_guest=True, methods=["GET"])
def callback(state=None, code=None, error=None, **kwargs):
    from open_practice import _t026 as portal

    try:
        check()
        person = LOGIN.complete(state, code, error, read_secret=SECRET.read_text)
        user = frappe.session.user
        if user in (portal.PATIENT, portal.SHARED):
            view = portal.opaque()
            context = portal.Context("patient", identity=person, signed_in=True)
            portal.save(context, view, portal.opaque())
            frappe.local.cookie_manager.set_cookie(portal.COOKIE, view, secure=True, httponly=True,
                                                   max_age=portal.TTL, samesite="Lax")
        frappe.db.commit()
        return redirect(portal.PATH)
    except (Held, requests.RequestException, jwt.PyJWTError, PermissionError, ValueError, KeyError, TypeError):
        return Response("Sign-in unavailable", status=403,
                        headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"})
