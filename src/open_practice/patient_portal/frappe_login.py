"""Frappe sign-in for the isolated portal. Hosts own entry points, configuration and grants."""

from base64 import urlsafe_b64encode
from dataclasses import dataclass, field
from hashlib import sha256
from hmac import compare_digest
import json
import os
import re
from secrets import token_hex
from typing import Callable
from urllib.parse import urlencode, urlsplit

import frappe

from open_practice import frappe_keycloak as oidc

from .frappe_site import PORTAL_CALLBACK
from .identity import Keycloak, Principal
from .workflows import require


FLOW_COOKIE = "__Host-openpractice-portal-flow"
SESSION_KEY = "openpractice_portal_identity"


@dataclass(frozen=True, slots=True)
class PortalLogin:
    """Use server configuration and a prelinked local user. Never enroll or assign roles."""

    provider: Keycloak
    origin: str
    callback: str
    admit_user: Callable[[str], bool] | None = field(default=None, repr=False)

    @classmethod
    def for_site(cls, *, admit_user: Callable[[str], bool]):
        """Read the current site's public registration each time. The host supplies proof and grants."""
        settings = frappe.conf.get("open_practice_portal_keycloak")
        if (frappe.conf.get("open_practice_portal_sign_in") != 1 or not callable(admit_user)
                or not isinstance(settings, dict) or set(settings) != {"origin", "issuer", "client"}
                or not all(isinstance(v, str) and v and not any(c.isspace() for c in v)
                           for v in settings.values())):
            raise frappe.DoesNotExistError
        try:
            provider = Keycloak(settings["issuer"], settings["client"])
            return cls(provider, settings["origin"], PORTAL_CALLBACK, admit_user=admit_user)
        except ValueError:
            raise frappe.DoesNotExistError from None

    def _check_entry(self, user):
        """A site can restrict this client to specific linked accounts. No practice rights are implied."""
        if self.admit_user is not None:
            require(self.admit_user(user) is True)

    def __post_init__(self):
        site = urlsplit(self.origin)
        issuer = urlsplit(self.provider.issuer)
        if (site.scheme != "https" or not site.hostname or site.username is not None
                or self.origin != "https://" + site.netloc
                or issuer.scheme != "https" or not issuer.hostname or issuer.username is not None
                or issuer.query or issuer.fragment
                or not self.callback.startswith("/api/method/") or "?" in self.callback or "#" in self.callback):
            raise ValueError("Configure HTTPS origins and a fixed Frappe callback.")

    def _scope(self):
        require(frappe.request.is_secure and "https://" + frappe.request.host == self.origin)
        return oidc._digest(json.dumps([self.provider.issuer, self.provider.client, self.origin, self.callback]))

    def current(self, user: str) -> Principal:
        """Read the actor for this request without inferring any patient or practice access."""
        scope = self._scope()
        require(user == frappe.session.user and user not in frappe.STANDARD_USERS)
        saved = frappe.session.data.get(SESSION_KEY)
        require(isinstance(saved, dict) and saved.get("scope") == scope)
        actor = saved.get("actor")
        require(oidc._valid_key(actor))
        link = frappe.db.get_value(oidc.IDENTITY, actor, ["local_user", "issuer", "subject"], as_dict=True)
        require(link and link.local_user == user and link.issuer == self.provider.issuer
                and oidc._identity_name(link.issuer, link.subject) == actor)
        self._check_entry(user)
        return Principal(self.provider.issuer, self.provider.client, actor)

    def begin(self) -> str:
        scope = self._scope()
        state, nonce, browser, verifier = (token_hex(32) for _ in range(4))
        challenge = urlsafe_b64encode(sha256(verifier.encode("ascii")).digest()).rstrip(b"=").decode("ascii")
        oidc._store("portal", state, {
            "nonce": nonce, "verifier": verifier, "browser": oidc._digest(browser),
            "prior": frappe.session.user, "scope": scope,
        })
        frappe.local.cookie_manager.set_cookie(FLOW_COOKIE, browser, secure=True, httponly=True,
                                               max_age=oidc.FLOW_SECONDS, samesite="Lax")
        query = urlencode(dict(response_type="code", scope="openid", client_id=self.provider.client,
                               redirect_uri=self.origin + self.callback, state=state, nonce=nonce,
                               code_challenge=challenge, code_challenge_method="S256", prompt="login"))
        return self.provider.issuer + "/protocol/openid-connect/auth?" + query

    def _consume(self, state):
        scope = self._scope()
        browser = frappe.request.cookies.get(FLOW_COOKIE)
        require(oidc._valid_key(state) and oidc._valid_key(browser))
        expected = oidc._digest(browser)
        pending = oidc._read("portal", state)
        require(pending and compare_digest(pending["browser"], expected) and pending["scope"] == scope)
        flow = oidc._read("portal", state, consume=True)
        frappe.local.cookie_manager.set_cookie(FLOW_COOKIE, "", secure=True, httponly=True,
                                               max_age=0, samesite="Lax")
        require(flow and flow == pending and flow["prior"] == frappe.session.user)
        return flow

    def complete(self, state, code, error, *, read_secret: Callable[[], str]) -> Principal:
        """The host owns the transaction and chooses the authorized landing view separately."""
        flow = self._consume(state)
        require(not error and isinstance(code, str) and 0 < len(code) <= 2048)
        secret = read_secret()
        require(isinstance(secret, str) and secret)
        config = (self.origin, self.provider.issuer, self.provider.client, secret)
        person = self.provider.exchange(config, flow, code, callback=self.callback)
        user = frappe.db.get_value(oidc.IDENTITY, person.actor, "local_user")
        require(user and user not in frappe.STANDARD_USERS and frappe.db.get_value("User", user, "enabled"))
        if flow["prior"] == "Guest":
            self._check_entry(user)
        else:
            require(self.current(user) == person)
        frappe.flags.open_practice_oidc_user = user
        frappe.local.login_manager.login_as(user)
        self._remember(person, flow["scope"])
        return person

    def _remember(self, person, scope):
        frappe.session.data[SESSION_KEY] = {"actor": person.actor, "scope": scope}
        frappe.local.session_obj.update(force=True)


def _native_staff_enabled():
    return (os.environ.get("OPEN_PRACTICE_PORTAL_INVITATIONS") == "1"
            and frappe.conf.get("open_practice_portal_invitations") == 1
            and frappe.conf.get("open_practice_portal_native_staff") == 1
            and oidc.staff_sso_required())


def _staff_login(settings):
    origin, issuer, client = settings
    return PortalLogin(Keycloak(issuer, client), origin, oidc.CALLBACK)


def remember_native_staff(user, settings, subject):
    """After native staff login only, retain its verified identity without conferring any role."""
    if not _native_staff_enabled():
        return
    login = _staff_login(settings)
    person = login.provider._verified_subject(subject)
    require(user == frappe.session.user and user not in frappe.STANDARD_USERS)
    require(frappe.db.get_value(oidc.IDENTITY, person.actor, "local_user") == user)
    login._remember(person, login._scope())


def current_native_staff(user):
    """Recheck the live native configuration, session scope and subject link on each request."""
    require(_native_staff_enabled())
    config = oidc.configuration()
    require(config)
    return _staff_login(config[:3]).current(user)


def native_staff_request(config, query):
    """Push the login hint to the configured Keycloak realm before redirecting the browser."""
    if not _native_staff_enabled():
        return query
    _, issuer, client, secret = config
    try:
        reply = oidc.requests.post(
            issuer + "/protocol/openid-connect/ext/par/request",
            auth=(client, secret), data=query, allow_redirects=False, timeout=(5, 10),
        )
        result = reply.json() if reply.status_code == 201 else None
    except (oidc.requests.RequestException, ValueError):
        result = None
    if isinstance(result, dict):
        uri, seconds = result.get("request_uri"), result.get("expires_in")
        if (isinstance(uri, str) and re.fullmatch(r"urn:ietf:params:oauth:request_uri:[A-Za-z0-9._~-]{1,512}", uri)
                and type(seconds) is int and seconds > 0):
            return {"client_id": client, "request_uri": uri}
    # Do not fall back to an authorization URL containing staff contact information.
    raise frappe.ValidationError("Sign-in is temporarily unavailable. Please try again.")
