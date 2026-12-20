"""Private installed T026 login. Copied only to the isolated registry test site."""

from base64 import urlsafe_b64encode
from hashlib import sha256
from hmac import compare_digest
from pathlib import Path
from secrets import token_hex
from urllib.parse import urlencode

import frappe
import jwt
import requests
from werkzeug.wrappers import Response

import t026_store
from open_practice import frappe_keycloak as oidc
from open_practice.patient_portal.identity import Keycloak, Principal
from open_practice.patient_portal.workflows import Held, require


ISSUER = "https://localhost:9444/realms/portal-test"
CLIENT = "openpractice-t026"
ORIGIN = "https://127.0.0.1:8443"
IDP = Keycloak(ISSUER, CLIENT)
FLOW = "__Host-t026-flow"
BEGIN = "/api/method/open_practice._t026_oidc.begin"
CALLBACK = "/api/method/open_practice._t026_oidc.callback"
BUTTON = f'<a role="button" href="{BEGIN}">Sign in with Keycloak</a>'
SECRET = Path("/tmp/t026-client")
FACILITY = "synthetic.facility@registry.test"


def check():
    t026_store.check_site()
    require(frappe.conf.get("t026_keycloak") == 1 and frappe.request.host == "127.0.0.1:8443"
            and frappe.request.is_secure)


def principal(user):
    """Recheck the session's verified actor against its current local link on each request."""
    check()
    require(user == frappe.session.user and user != "Guest")
    actor = frappe.session.data.get("t026_actor")
    require(oidc._valid_key(actor))
    binding = frappe.db.get_value(oidc.IDENTITY, actor, ["local_user", "issuer", "subject"], as_dict=True)
    require(binding and binding.local_user == user and binding.issuer == ISSUER
            and oidc._identity_name(ISSUER, binding.subject) == actor)
    return Principal(ISSUER, CLIENT, actor)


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
    state, nonce, browser, verifier = (token_hex(32) for _ in range(4))
    challenge = urlsafe_b64encode(sha256(verifier.encode("ascii")).digest()).rstrip(b"=").decode("ascii")
    oidc._store("portal", state, {
        "nonce": nonce, "verifier": verifier, "browser": oidc._digest(browser), "prior": frappe.session.user,
    })
    frappe.local.cookie_manager.set_cookie(FLOW, browser, secure=True, httponly=True,
                                           max_age=oidc.FLOW_SECONDS, samesite="Lax")
    query = urlencode(dict(response_type="code", scope="openid", client_id=CLIENT, redirect_uri=ORIGIN + CALLBACK,
                           state=state, nonce=nonce, code_challenge=challenge, code_challenge_method="S256",
                           prompt="login"))
    return redirect(ISSUER + "/protocol/openid-connect/auth?" + query)


@frappe.whitelist(allow_guest=True, methods=["GET"])
def callback(state=None, code=None, error=None, **kwargs):
    from open_practice import _t026 as portal

    try:
        check()
        browser = frappe.request.cookies.get(FLOW)
        require(oidc._valid_key(state) and oidc._valid_key(browser))
        flow = oidc._read("portal", state)
        require(flow and compare_digest(flow["browser"], oidc._digest(browser)))
        flow = oidc._read("portal", state, consume=True)
        frappe.local.cookie_manager.set_cookie(FLOW, "", secure=True, httponly=True, max_age=0, samesite="Lax")
        require(flow and flow["prior"] == frappe.session.user and not error
                and isinstance(code, str) and 0 < len(code) <= 2048)
        config = (ORIGIN, ISSUER, CLIENT, SECRET.read_text())
        person = IDP.exchange(config, flow, code, callback=CALLBACK)
        user = frappe.db.get_value(oidc.IDENTITY, person.actor, "local_user")
        require(user and user not in frappe.STANDARD_USERS and frappe.db.get_value("User", user, "enabled"))
        require(flow["prior"] in ("Guest", user))
        if flow["prior"] != "Guest":
            require(principal(user) == person)
        frappe.flags.open_practice_oidc_user = user
        frappe.local.login_manager.login_as(user)
        frappe.session.data.t026_actor = person.actor
        frappe.local.session_obj.update(force=True)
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
