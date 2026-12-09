"""Keycloak sign-in and invitation acceptance for the synthetic QA site."""

from base64 import urlsafe_b64encode
from datetime import timedelta
from functools import lru_cache
from hashlib import sha256
from hmac import compare_digest
import json
import re
from secrets import token_hex
from urllib.parse import urlencode

import frappe
import jwt
import requests
from frappe.handler import logout
from frappe.rate_limiter import rate_limit
from frappe.utils import get_datetime, now_datetime

from open_practice.frappe_account_signup import (
    ACCESS, DOCTYPE, PRACTICE, QA_ORIGIN, _digest, _join_provider, _locked_request, _new_website_user,
    _provider_destination, _provider_invitation, _require_guest, _valid_key,
    _can_use_email_link, normalize_email, qa_site_origin, signup_origin,
)
from open_practice.frappe_practice_onboarding import ROLE
from open_practice.frappe_session_desk import enabled


IDENTITY = "OpenPractice Identity"
QA_ISSUER = "https://keycloak.opensoft.dev/realms/opensoft"
CALLBACK = "/api/method/open_practice.frappe_keycloak.callback"
FRESH_SIGN_IN = "/start?sign-in=1#work-email"
SIGN_OUT_STATE = "account-sign-out"
SWITCH_ACCOUNT_STATE = "account-switch"
FLOW_SECONDS = 600
INVITE_LIFETIME = timedelta(days=1)


def configuration():
    origin = qa_site_origin()
    if not origin or frappe.conf.get("open_practice_keycloak") != 1:
        return None
    issuer = frappe.conf.get("open_practice_keycloak_issuer")
    if issuer != QA_ISSUER and not (
        origin != QA_ORIGIN
        and isinstance(issuer, str)
        and re.fullmatch(r"https://[a-z0-9-]+\.test:[0-9]{1,5}/realms/[a-z0-9-]+", issuer)
    ):
        raise frappe.ValidationError("The QA identity issuer is not configured.")
    client = frappe.conf.get("open_practice_keycloak_client")
    secret = frappe.conf.get("open_practice_keycloak_secret")
    if not client or not secret:
        raise frappe.ValidationError("The QA identity client is not configured.")
    return origin, issuer, client, secret


def _cookie_name():
    return "__Host-openpractice-oidc" if qa_site_origin() == QA_ORIGIN else "openpractice-oidc"


def _browser_token():
    value = frappe.request.cookies.get(_cookie_name())
    return value if _valid_key(value) else None


def _set_browser_token(value):
    frappe.local.cookie_manager.set_cookie(
        _cookie_name(), value, httponly=True, secure=qa_site_origin() == QA_ORIGIN,
        max_age=FLOW_SECONDS if value else 0,
    )


def _cache_key(kind, token):
    return frappe.cache.make_key(f"openpractice:keycloak:{kind}:{_digest(token)}")


def _store(kind, token, payload):
    frappe.cache.set(_cache_key(kind, token), json.dumps(payload), ex=FLOW_SECONDS)


def _read(kind, token, *, consume=False):
    if not token:
        return None
    key = _cache_key(kind, token)
    value = frappe.cache.getdel(key) if consume else frappe.cache.get(key)
    return json.loads(value) if value else None


def _redirect(path):
    frappe.response["type"] = "redirect"
    frappe.response["location"] = path


@frappe.whitelist(allow_guest=True, methods=["POST"])
@rate_limit(limit=20, seconds=600)
def begin(email=None, invite=None, join_invite=None):
    config = _require_keycloak_guest()
    if invite and join_invite:
        frappe.throw("Choose one invitation.")
    invitation = invite or join_invite
    if invitation and not signup_origin():
        frappe.throw("Invitations are currently paused.")
    origin, issuer, client, _ = config
    if invitation and (
        not isinstance(invitation, str) or not re.fullmatch(r"[0-9a-f]{64}\.[0-9a-f]{64}", invitation)
    ):
        frappe.throw("This invitation is invalid.")
    try:
        hint = normalize_email(email) if not invite else None
    except ValueError as error:
        frappe.throw(str(error))
    browser = token_hex(32)
    state = token_hex(32)
    nonce = token_hex(32)
    verifier = token_hex(32)
    challenge = urlsafe_b64encode(sha256(verifier.encode("ascii")).digest()).rstrip(b"=").decode("ascii")
    _store("flow", state, {
        "browser": _digest(browser), "nonce": nonce, "verifier": verifier,
        "invite": invite, "join_invite": join_invite,
    })
    _set_browser_token(browser)
    query = {
        "client_id": client, "redirect_uri": origin + CALLBACK, "response_type": "code",
        "scope": "openid email", "state": state, "nonce": nonce,
        "code_challenge": challenge, "code_challenge_method": "S256",
    }
    if hint:
        query["login_hint"] = hint
    if invitation:
        query["prompt"] = "login"
    return {"location": issuer + "/protocol/openid-connect/auth?" + urlencode(query)}


@lru_cache(maxsize=2)
def _jwks(issuer):
    return jwt.PyJWKClient(issuer + "/protocol/openid-connect/certs", timeout=5)


def _claims(config, flow, code):
    origin, issuer, client, secret = config
    response = requests.post(
        issuer + "/protocol/openid-connect/token",
        auth=(client, secret),
        data={
            "grant_type": "authorization_code", "code": code, "redirect_uri": origin + CALLBACK,
            "code_verifier": flow["verifier"],
        },
        timeout=(5, 10), allow_redirects=False,
    )
    if response.status_code != 200:
        raise ValueError("Code exchange failed")
    token = response.json()["id_token"]
    claims = jwt.decode(
        token, _jwks(issuer).get_signing_key_from_jwt(token).key, algorithms=["RS256"],
        audience=client, issuer=issuer, options={"require": ["iat", "exp", "iss", "aud", "sub", "nonce"]},
    )
    audience = claims["aud"]
    if claims.get("azp", client) != client or (
        isinstance(audience, list) and len(audience) > 1 and claims.get("azp") != client
    ):
        raise ValueError("Invalid authorized party")
    if claims["nonce"] != flow["nonce"] or not _valid_subject(claims["sub"]):
        raise ValueError("Invalid identity response")
    return claims


def _valid_subject(subject):
    return isinstance(subject, str) and bool(re.fullmatch(r"[!-~]{1,140}", subject))


def _identity_name(issuer, subject):
    return _digest(json.dumps([issuer, subject], separators=(",", ":")))


def _bind(user, issuer, subject):
    name = _identity_name(issuer, subject)
    current = frappe.db.get_value(IDENTITY, name, "local_user")
    if current == user:
        return
    if current or frappe.db.exists(IDENTITY, {"local_user": user}):
        frappe.throw("The identity or local user is already linked.")
    frappe.get_doc({
        "doctype": IDENTITY, "local_user": user, "issuer": issuer, "subject": subject,
    }).insert(ignore_permissions=True, set_name=name)


def link_existing_user(user, subject):
    """Run from the site bench after confirming the QA Keycloak subject."""
    config = configuration()
    if not config or not _valid_subject(subject):
        frappe.throw("A configured QA issuer and a valid subject are required.")
    if not _enabled_admin(user):
        frappe.throw("Choose an enabled practice administrator.")
    _bind(user, config[1], subject)


def staff_sso_required():
    return bool(
        qa_site_origin() and frappe.conf.get("open_practice_keycloak") == 1
        and frappe.conf.get("open_practice_staff_sso_only") == 1
    )


def require_bound_user_sso(login_manager):
    user = login_manager.user
    if (
        user and user not in frappe.STANDARD_USERS
        and frappe.conf.get("open_practice_keycloak") == 1 and qa_site_origin()
        and frappe.flags.open_practice_oidc_user != user
        and frappe.flags.open_practice_email_link_user != user
        and (staff_sso_required() or frappe.db.exists(IDENTITY, {"local_user": user}))
    ):
        frappe.throw("Use the openPractice Keycloak sign-in at /start.", frappe.AuthenticationError)


def _enabled_admin(user):
    return bool(
        user and frappe.db.get_value("User", user, "enabled") and ROLE in frappe.get_roles(user)
    )


def _verified_email(claims):
    if claims.get("email_verified") is True:
        try:
            return normalize_email(claims.get("email"))
        except ValueError:
            pass
    return None


def _accept_invite(invite, claims):
    request_id, token = invite.split(".")
    try:
        request = _locked_request(request_id)
    except frappe.DoesNotExistError:
        return None
    if (
        not request.verified_at or not request.invited_at or not request.keycloak_invite_digest
        or now_datetime() >= get_datetime(request.invited_at) + INVITE_LIFETIME
        or not compare_digest(request.keycloak_invite_digest, _digest(token))
        or request.email != _verified_email(claims)
        or frappe.db.exists("User", {"email": request.email})
    ):
        return None
    user = frappe.get_doc({
        "doctype": "User", "email": request.email, "first_name": "Practice administrator",
        "enabled": 1, "user_type": "Website User", "redirect_url": "/new-practice",
        "send_welcome_email": 0, "roles": [{"role": ROLE}],
    }).insert(ignore_permissions=True)
    _bind(user.name, claims["iss"], claims["sub"])
    request.keycloak_invite_digest = None
    request.self_service_creator = 1
    request.save(ignore_permissions=True)
    return user.name


def _accept_provider_oidc(invite, claims, linked_user):
    record = _provider_invitation(*invite.split("."))
    if not record:
        return None
    account = frappe.db.get_value(
        "User", {"email": record.email}, ["name", "enabled", "user_type"], as_dict=True,
    )
    if record.member and (not account or record.member != account.name):
        return None
    if linked_user:
        if not account or not account.enabled or account.name != linked_user:
            return None
        return linked_user, _join_provider(record, linked_user)

    # The one-time link proves access to the invited mailbox. The signed identity
    # must present the same address, even if its broker did not mark it verified.
    try:
        if normalize_email(claims.get("email")) != record.email:
            return None
    except ValueError:
        return None
    if account:
        if (
            not account.enabled or account.user_type != "Website User"
            or not (
                _can_use_email_link(record.email, frappe.get_doc("User", account.name), frappe.db.get_value(
                    DOCTYPE, {"email": record.email}, ["email_link_user_created_at"], as_dict=True,
                ))
                or (
                    not (set(frappe.get_roles(account.name)) - {"All", "Guest"})
                    and frappe.db.exists(ACCESS, {"member": account.name})
                )
            )
            or frappe.db.exists(IDENTITY, {"local_user": account.name})
        ):
            return None
        user = account.name
    else:
        user = _new_website_user(record.email, _provider_destination(record)).name
    _bind(user, claims["iss"], claims["sub"])
    return user, _join_provider(record, user)


@frappe.whitelist(methods=["POST"])
def end_session(switch_account=False):
    if not enabled():
        raise frappe.DoesNotExistError
    config = configuration()
    switch_account = switch_account is True
    location = "/"
    if switch_account:
        location = FRESH_SIGN_IN if config else "/login?redirect-to=%2F"
    if config:
        origin, issuer, client, _ = config
        if frappe.db.exists(IDENTITY, {"issuer": issuer, "local_user": frappe.session.user}):
            query = urlencode({
                "client_id": client,
                "post_logout_redirect_uri": origin + CALLBACK,
                "state": SWITCH_ACCOUNT_STATE if switch_account else SIGN_OUT_STATE,
            })
            location = issuer + "/protocol/openid-connect/logout?" + query
    logout()
    return {"location": location}


@frappe.whitelist(allow_guest=True, methods=["GET"])
def callback(state=None, code=None, error=None):
    config = _require_keycloak_guest()
    if code is None and error is None and state in (SIGN_OUT_STATE, SWITCH_ACCOUNT_STATE):
        return _redirect(FRESH_SIGN_IN if state == SWITCH_ACCOUNT_STATE else "/")
    browser = _browser_token()
    flow = _read("flow", state) if _valid_key(state) and browser else None
    if not flow or not compare_digest(flow["browser"], _digest(browser)):
        return _redirect("/start?access=retry")
    flow = _read("flow", state, consume=True)
    _set_browser_token("")
    if not flow or error or not isinstance(code, str) or not code or len(code) > 2048:
        return _redirect("/start?access=retry")
    try:
        claims = _claims(config, flow, code)
    except (requests.RequestException, jwt.PyJWTError, ValueError, KeyError, TypeError):
        return _redirect("/start?access=retry")

    user = frappe.db.get_value(IDENTITY, _identity_name(claims["iss"], claims["sub"]), "local_user")
    if flow["invite"] and not user:
        user = _accept_invite(flow["invite"], claims) if signup_origin() else None
        if not user:
            return _redirect("/start?access=invalid-invite")
    destination = None
    if join_invite := flow.get("join_invite"):
        joined = _accept_provider_oidc(join_invite, claims, user) if signup_origin() else None
        if not joined:
            return _redirect("/start?access=invalid-invite")
        user, destination = joined
    elif _enabled_admin(user):
        destination = "/" if frappe.db.exists(PRACTICE, {"practice_admin": user}) else "/new-practice"
    elif user and frappe.db.get_value("User", user, "enabled") and frappe.db.exists(ACCESS, {"member": user}):
        destination = "/my-practices"
    if destination:
        frappe.flags.open_practice_oidc_user = user
        frappe.local.login_manager.login_as(user)
        email = _verified_email(claims)
        if email and email == str(frappe.db.get_value("User", user, "email")).strip().lower():
            key = frappe.cache.make_key(f"openpractice:verified-email:{frappe.session.sid}")
            frappe.cache.set(key, email, ex=86400)
        # Frappe's GET transaction does not commit application changes by default.
        frappe.db.commit()
        return _redirect(destination)

    email = _verified_email(claims)
    if email and not user:
        if not signup_origin():
            return _redirect("/start?access=closed")
        browser = token_hex(32)
        _store("request", browser, {"email": email})
        _set_browser_token(browser)
        return _redirect("/start?access=request")
    return _redirect("/start?access=unavailable")


def _require_keycloak_guest():
    config = configuration()
    if not config:
        raise frappe.DoesNotExistError
    if frappe.session.user != "Guest":
        raise frappe.PermissionError
    return config


def request_available():
    return bool(signup_origin() and _read("request", _browser_token()))


@frappe.whitelist(allow_guest=True, methods=["POST"])
@rate_limit(limit=10, seconds=600)
def request_access():
    _require_guest()
    if not configuration():
        raise frappe.DoesNotExistError
    approval = _read("request", _browser_token(), consume=True)
    _set_browser_token("")
    if not approval:
        frappe.throw("Sign in again before requesting access.")
    email = approval["email"]
    if not frappe.db.exists("User", {"email": email}):
        request_id = _digest(email)
        if not frappe.db.exists(DOCTYPE, request_id):
            frappe.get_doc({"doctype": DOCTYPE, "email": email}).insert(
                ignore_permissions=True, ignore_if_duplicate=True, set_name=request_id,
            )
        request = _locked_request(request_id)
        if not request.verified_at:
            request.verified_at = now_datetime()
            request.token_digest = None
            request.save(ignore_permissions=True)
    return {"accepted": True}
