"""Connected Logins. The fixed pilot issuer is never inferred from a request."""

import time
from hmac import compare_digest
from secrets import token_urlsafe
from urllib.parse import urlencode

import frappe
import requests
from frappe.handler import logout
from frappe.rate_limiter import rate_limit

from open_practice.frappe_account_signup import ACCESS, PRACTICE
from open_practice.frappe_keycloak import IDENTITY, _identity_name
from open_practice.staff_oidc import (
    AGE,
    CHARTS,
    ERRORS,
    HOME,
    PARTNER,
    PROTOCOL,
    TIMEOUT,
    audit,
    config,
    finish,
    key,
    put,
    read,
    redirect,
    require,
    session_key,
    sid,
    start,
)

PAGE = "/connected-logins"
RECOVER = PAGE + "?result=retry"
ADMIN = "https://home.test:8443/admin/realms/home/users/"
FED = "/federated-identity"


class Binding:
    """Disposable realm adapter. The application never stores a management token."""

    def __init__(self, cfg, subject):
        members = cfg.get("members")
        require(isinstance(members, list) and members and len(set(members)) == len(members))
        require(
            all(isinstance(m, str) and m.isascii() and m.replace("-", "").isalnum() for m in members)
        )
        require(subject in members)
        self.members = members
        self.subject = subject
        self.url = ADMIN + subject
        response = requests.post(
            HOME + PROTOCOL + "token",
            auth=("binding", cfg["binding"]),
            data={"grant_type": "client_credentials"},
            timeout=TIMEOUT,
            allow_redirects=False,
        )
        require(response.status_code == 200)
        self.headers = {"Authorization": "Bearer " + response.json()["access_token"]}

    def call(self, path, method="GET", payload=None, *, member=None):
        require(member is None or (member in self.members and method == "GET" and path == FED))
        response = requests.request(
            method,
            (ADMIN + member if member else self.url) + path,
            headers=self.headers,
            json=payload,
            timeout=TIMEOUT,
            allow_redirects=False,
        )
        if method == "GET":
            require(response.status_code == 200)
            return response.json()
        return response.status_code

    def owners(self, remote):
        # The fixed roster is the complete pilot population. No directory-wide
        # query permission is needed. An unreadable member stops the decision.
        return [
            member
            for member in self.members
            if any(
                item["identityProvider"] == "hospital" and item["userId"] == remote
                for item in self.call(FED, member=member)
            )
        ]

    def linked(self):
        matches = [r["userId"] for r in self.call(FED) if r["identityProvider"] == "hospital"]
        if not matches:
            return None
        require(len(matches) == 1 and self.owners(matches[0]) == [self.subject])
        return matches[0]

    def connect(self, remote, until):
        # Callers hold the home lock first. Serialize claims by partner identity as well.
        with frappe.cache.lock(key("hospital", remote), timeout=90, blocking_timeout=10):
            existing = self.linked()
            if existing:
                require(existing == remote)
                return
            require(self.owners(remote) == [] and time.time() < until)
            self.call(
                FED + "/hospital",
                "POST",
                dict(identityProvider="hospital", userId=remote, userName=remote),
            )
            # Read back both directions. A retry after a lost reply finds the existing pair.
            require(self.linked() == remote)

    def disconnect(self, remote, fallback):
        require(fallback and any(c["type"] == "password" for c in self.call("/credentials")))
        require(remote)
        with frappe.cache.lock(key("hospital", remote), timeout=90, blocking_timeout=10):
            require(self.linked() == remote)
            require(self.call(FED + "/hospital", "DELETE") == 204)
            require(self.linked() is None and not self.owners(remote))
            self.end()

    def end(self):
        require(self.call("/logout", "POST") == 204)


def bound(subject):
    user = frappe.db.get_value(IDENTITY, _identity_name(HOME, subject), "local_user")
    require(user and user not in frappe.STANDARD_USERS and frappe.db.get_value("User", user, "enabled"))
    return user


def provider(user, practice):
    return bool(
        frappe.db.exists(PRACTICE, practice)
        and frappe.db.exists(ACCESS, {"member": user, "practice": practice})
    )


def allowed(user, practice=None):
    if practice:
        return bool(
            practice in CHARTS
            and (
                provider(user, practice)
                or frappe.db.get_value(PRACTICE, practice, "practice_admin") == user
            )
        )
    return any(allowed(user, k) for k in CHARTS)


def live(cfg, identity):
    user = bound(identity["sub"])
    binding = Binding(cfg, identity["sub"])
    require(identity["exp"] > time.time() and binding.call("")["enabled"])
    require(any(s["id"] == identity["sid"] for s in binding.call("/sessions")))
    if identity.get("partner"):
        require(binding.linked() == identity["partner"])
    return user


def account():
    identity = read("session", session_key())
    require(identity and bound(identity["sub"]) == frappe.session.user)
    return identity


def before_request():
    if not (frappe.conf.get("staff_sso_pilot") or {}).get("enabled"):
        return
    cfg = config()
    if frappe.session.user == "Guest":
        return
    try:
        user = live(cfg, account())
        require(allowed(user))
    except ERRORS:
        audit("practice access ended")
        logout()
        if (
            frappe.request.method == "GET"
            and frappe.request.path == PAGE
            and frappe.session.user == "Guest"
        ):
            frappe.form_dict["result"] = "retry"
            return
        raise frappe.PermissionError from None


def enabled():
    if not (frappe.conf.get("staff_sso_pilot") or {}).get("enabled"):
        return False
    try:
        config()
        return bool(account())
    except (frappe.DoesNotExistError, ValueError):
        return False


def launchable(practice):
    return enabled() and practice in config()["charts"] and provider(frappe.session.user, practice)


def stop():
    audit("practice denied")
    redirect(RECOVER)


@frappe.whitelist(allow_guest=True, methods=["POST"])
@rate_limit(limit=60, seconds=60)
def begin(action):
    cfg = config()
    try:
        if action == "home":
            require(frappe.session.user == "Guest")
            return start(cfg, "home", prompt="login")
        require(action in ("link", "unlink"))
        identity = account()
        remote = Binding(cfg, identity["sub"]).linked()
        if action == "unlink":
            require(remote and cfg.get("recovery") is True)
        else:
            require(not remote)
        start(cfg, action, data={"sub": identity["sub"], "remote": remote}, prompt="login", max_age=0)
    except ERRORS:
        stop()


@frappe.whitelist(allow_guest=True, methods=["GET"])
@rate_limit(limit=60, seconds=60)
def hospital(practice=None):
    cfg = config()
    try:
        require(not practice or practice in CHARTS)
        response = requests.get(
            PARTNER + "/.well-known/openid-configuration", timeout=TIMEOUT, allow_redirects=False
        )
        require(response.status_code == 200 and response.json()["issuer"] == PARTNER)
        start(cfg, "arrival", partner=True, data={"practice": practice}, prompt="none")
    except ERRORS:
        stop()


def sign_in(cfg, flow, claims):
    sub = claims["sub"]
    user = bound(sub)
    data = flow["data"]
    remote = data.get("partner")
    practice = data.get("practice")
    require(claims.get("source") in (None, "hospital"))
    require(allowed(user, practice))
    require(frappe.session.user in ("Guest", user))
    if remote or claims.get("source"):
        linked = Binding(cfg, sub).linked()
        require(linked and (not remote or linked == remote))
        remote = linked
    identity = dict(sub=sub, partner=remote, sid=claims["sid"], exp=claims["exp"])
    require(live(cfg, identity) == user)
    if frappe.session.user == "Guest":
        frappe.flags.open_practice_oidc_user = user
        frappe.local.login_manager.login_as(user)
        frappe.db.commit()
    put("session", session_key(), identity, ttl=900)
    audit("practice signed in")
    redirect("/home" + ("?" + urlencode({"practice": practice}) if practice else ""))


@frappe.whitelist(allow_guest=True, methods=["GET"])
def callback(state=None, code=None):
    cfg = config()
    try:
        flow, claims = finish(cfg, state, code)
        action, data = flow["action"], flow["data"]
        if action == "arrival":
            return start(cfg, "broker", data=dict(data, partner=claims["sub"]), kc_idp_hint="hospital")
        if action in ("home", "broker"):
            return sign_in(cfg, flow, claims)
        identity = account()
        require(data["sub"] == identity["sub"])
        if action == "proof":
            require(data["until"] > time.time())
            attempt = token_urlsafe(32)
            put(
                "pending",
                attempt,
                dict(
                    sub=data["sub"],
                    remote=claims["sub"],
                    owner=sid(),
                    label=claims.get("preferred_username", "Hospital account"),
                    until=data["until"],
                ),
            )
            return redirect(PAGE + "?attempt=" + attempt)
        require(claims["sub"] == identity["sub"])
        if action == "link":
            data["until"] = flow["started"] + AGE
            return start(cfg, "proof", partner=True, data=data, prompt="login", max_age=0)
        require(action == "unlink")
        with frappe.cache.lock(key("owner", identity["sub"]), timeout=120, blocking_timeout=10):
            Binding(cfg, identity["sub"]).disconnect(data["remote"], cfg.get("recovery") is True)
        audit("disconnected")
        local_logout()
        receipt = token_urlsafe(32)
        put("disconnect", receipt, True, ttl=45)
        frappe.local.cookie_manager.set_cookie(
            "__Host-staff-disconnected", receipt, httponly=True, secure=True, samesite="Lax", max_age=45
        )
        redirect(PAGE + "?result=disconnected")
    except ERRORS:
        stop()


def pending(attempt):
    item = read("pending", attempt)
    require(
        item
        and item["owner"] == sid()
        and account()["sub"] == item["sub"]
        and item["until"] > time.time()
    )
    return item


@frappe.whitelist(methods=["POST"])
def confirm(attempt, decision):
    cfg = config()
    try:
        user = account()["sub"]
        with frappe.cache.lock(key("owner", user), timeout=120, blocking_timeout=10):
            item = pending(attempt)
            if decision == "cancel":
                require(not item.get("done"))
                read("pending", attempt, once=True)
                audit("cancelled")
                return redirect(PAGE)
            require(decision == "connect")
            binding = Binding(cfg, user)
            if item.get("done"):
                require(binding.linked() == item["remote"])
            else:
                binding.connect(item["remote"], item["until"])
                put("pending", attempt, dict(item, done=True))
                audit("connected")
        redirect(PAGE + "?result=connected")
    except ERRORS:
        stop()


@frappe.whitelist(methods=["POST"])
def launch(practice):
    cfg = config()
    try:
        require(launchable(practice))
        chart = cfg["charts"][practice]
        client = chart["client"]
        require(client == practice and client in CHARTS)
        ticket = token_urlsafe(32)
        put(
            "launch",
            ticket,
            dict(
                session=session_key(),
                practice=practice,
                client=client,
                subject=chart["subjects"][account()["sub"]],
            ),
            ttl=45,
        )
        redirect(
            "https://" + client + ".test:8000/api/method/open_chart.staff_sso.enter?ticket=" + ticket
        )
    except ERRORS:
        stop()


@frappe.whitelist(allow_guest=True, methods=["POST"])
@rate_limit(limit=180, seconds=60)
def verify_chart(client, subject, ticket=None, lease=None):
    """The chart server exchanges a single-use launch for a revocable practice check."""
    cfg = config()
    try:
        require(frappe.session.user == "Guest" and bool(ticket) != bool(lease))
        require(client in CHARTS)
        peer = cfg["charts"][client]
        channel = peer["channel"]
        require(
            peer["client"] == client
            and channel
            and compare_digest(channel, frappe.get_request_header("X-Chart-Channel") or "")
        )
        scope = read("launch", ticket, once=True) if ticket else read("lease", lease)
        require(scope and scope["practice"] == client == scope["client"] and scope["subject"] == subject)
        identity = read("session", scope["session"])
        require(identity and provider(live(cfg, identity), scope["practice"]))
        chart = cfg["charts"][scope["practice"]]
        require(chart["client"] == client and chart["subjects"][identity["sub"]] == subject)
        if ticket:
            lease = token_urlsafe(32)
            put("lease", lease, scope, ttl=900)
        return {"lease": lease, "practice": scope["practice"]}
    except ERRORS:
        audit("chart authorization denied")
        return {}


def forget_session(login_manager=None):
    if (frappe.conf.get("staff_sso_pilot") or {}).get("enabled"):
        read("session", session_key(), once=True)


def local_logout():
    forget_session()
    logout()


@frappe.whitelist(methods=["POST"])
def end(scope):
    cfg = config()
    try:
        identity = account()
        require(scope in ("local", "all"))
        if scope == "all":
            Binding(cfg, identity["sub"]).end()
        audit("coordinated logout" if scope == "all" else "local logout")
        redirect(PAGE)
    except ERRORS:
        stop()
    finally:
        local_logout()
