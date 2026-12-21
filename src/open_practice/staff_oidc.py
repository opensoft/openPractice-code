"""Optional staff SSO for disposable .test sites on a single Frappe bench."""

import json
import logging
import re
import time
from base64 import urlsafe_b64encode
from functools import lru_cache
from hashlib import sha256
from hmac import compare_digest
from secrets import token_urlsafe
from urllib.parse import urlencode

import frappe
import jwt
import requests
from redis.exceptions import LockError

HOME = "https://home.test:8443/realms/home"
PARTNER = "https://partner.test:8443/realms/partner"
APP = "https://practice.test:8000"
CHARTS = ("north", "south")
PROTOCOL = "/protocol/openid-connect/"
TIMEOUT = (3, 6)
ERRORS = (LockError, requests.RequestException, jwt.PyJWTError, ValueError, KeyError, TypeError)
AGE = 180


def config(kind="practice"):
    cfg = frappe.conf.get("staff_sso_pilot") or {}
    site = cfg.get("client")
    module = "open_chart" if kind == "chart" else "open_practice"
    if not (
        cfg.get("enabled") == 1
        and site in (CHARTS if kind == "chart" else ("practice",))
        and frappe.local.site == site + ".test"
        and frappe.conf.host_name == "https://" + site + ".test:8000"
        and cfg.get("issuer") == HOME
        and cfg.get("secret")
        and module + ".staff_sso.before_request" in frappe.get_hooks("before_request")
        and (
            kind == "chart" or "open_practice.staff_sso.forget_session" in frappe.get_hooks("on_logout")
        )
    ):
        raise frappe.DoesNotExistError
    return cfg


def require(condition):
    if not condition:
        raise ValueError("Sign-in could not be verified")


def audit(event):
    # Only static decision labels. Never log URLs, identity assertions or record content.
    logger = frappe.logger("staff_sign_in", allow_site=True, with_more_info=False)
    logger.setLevel(logging.INFO)
    logger.info(event)


def redirect(path):
    frappe.response.update(type="redirect", location=path)


def digest(value):
    return sha256(value.encode()).hexdigest()


def key(kind, value):
    return frappe.cache.make_key("staff-sso:" + kind + ":" + digest(value))


def put(kind, value, obj, ttl=AGE):
    frappe.cache.set(key(kind, value), json.dumps(obj), ex=ttl)


def read(kind, value, *, once=False):
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_-]{43}", value):
        return None
    raw = (frappe.cache.getdel if once else frappe.cache.get)(key(kind, value))
    return json.loads(raw) if raw else None


def sid():
    return digest(frappe.session.sid)


def session_key():
    return urlsafe_b64encode(bytes.fromhex(sid())).decode().rstrip("=")


def oauth(issuer, client, uri, **extra):
    nonce, state, verifier = (token_urlsafe(32) for _ in range(3))
    challenge = urlsafe_b64encode(sha256(verifier.encode()).digest()).decode().rstrip("=")
    params = dict(
        response_type="code",
        client_id=client,
        scope="openid email profile",
        redirect_uri=uri,
        state=state,
        nonce=nonce,
        code_challenge=challenge,
        code_challenge_method="S256",
        **extra,
    )
    return issuer + PROTOCOL + "auth?" + urlencode(params), dict(
        issuer=issuer, client=client, uri=uri, nonce=nonce, state=state, verifier=verifier
    )


def start(cfg, action, *, partner=False, data=None, **extra):
    chart = cfg["client"] in CHARTS
    module = "open_chart" if chart else "open_practice"
    uri = frappe.conf.host_name + "/api/method/" + module + ".staff_sso.callback"
    url, flow = oauth(PARTNER if partner else HOME, "broker" if partner else cfg["client"], uri, **extra)
    browser = token_urlsafe(32)
    frappe.local.cookie_manager.set_cookie(
        "__Host-staff-flow", browser, httponly=True, secure=True, samesite="Lax", max_age=AGE
    )
    flow.update(
        action=action, data=data or {}, browser=digest(browser), owner=sid(), started=time.time()
    )
    put("flow", flow["state"], flow)
    redirect(url)


@lru_cache(maxsize=2)
def keys(issuer):
    return jwt.PyJWKClient(issuer + PROTOCOL + "certs", timeout=5)


def exchange(flow, code, secret):
    require(isinstance(code, str) and 0 < len(code) <= 2048)
    issuer, client = flow["issuer"], flow["client"]
    result = requests.post(
        issuer + PROTOCOL + "token",
        auth=(client, secret),
        timeout=TIMEOUT,
        allow_redirects=False,
        data=dict(
            grant_type="authorization_code",
            code=code,
            redirect_uri=flow["uri"],
            code_verifier=flow["verifier"],
        ),
    )
    require(result.status_code == 200)
    token = result.json()["id_token"]
    claims = jwt.decode(
        token,
        keys(issuer).get_signing_key_from_jwt(token).key,
        algorithms=["RS256"],
        issuer=issuer,
        audience=client,
        options={"require": ["iat", "exp", "iss", "aud", "azp", "sub", "nonce", "sid", "auth_time"]},
    )
    require(
        claims["azp"] == client
        and claims["nonce"] == flow["nonce"]
        and re.fullmatch("[a-zA-Z0-9-]{1,140}", claims["sub"])
    )
    return claims


def finish(cfg, state, code):
    flow = read("flow", state, once=True)
    browser = frappe.request.cookies.get("__Host-staff-flow", "")
    require(
        flow and browser and compare_digest(flow["browser"], digest(browser)) and flow["owner"] == sid()
    )
    proof = flow["action"] in ("proof", "arrival")
    require(flow["client"] == ("broker" if proof else cfg["client"]))
    claims = exchange(flow, code, cfg["broker"] if proof else cfg["secret"])
    if flow["action"] in ("link", "unlink", "proof"):
        require(claims["auth_time"] >= int(flow["started"]) - 1 and not claims.get("source"))
    return flow, claims
