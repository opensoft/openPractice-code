"""Synthetic QA account signup and practice-scoped provider invitations."""

from datetime import timedelta
from hashlib import sha256
from hmac import compare_digest
from html import escape
import re
from secrets import token_hex
from urllib.parse import urlencode, urlsplit

import requests

import frappe
from frappe.rate_limiter import rate_limit
from frappe.utils import get_datetime, now_datetime, validate_email_address

from open_practice.frappe_practice_onboarding import DOCTYPE as PRACTICE, ROLE, SIGNUP_REQUEST, organization_email_domain
from open_practice.frappe_session_desk import enabled as practicelab_enabled


DOCTYPE = SIGNUP_REQUEST
ACCESS = "OpenPractice Practice Access"
OPERATOR_ROLE = "System Manager"
NEW_PRACTICE = "/new-practice"
WEBSITE_USER = "Website User"
QA_ORIGIN = "https://openpractice.opensoft.dev"
HEX_KEY = re.compile(r"[0-9a-f]{64}")
TOKEN_LIFETIME = timedelta(minutes=30)
INVITE_LIFETIME = timedelta(days=1)
RESEND_INTERVAL = timedelta(minutes=2)
SEND_WINDOW = timedelta(days=1)
MAX_EMAILS = 5
CAPTCHA_ACTION = "practice_join"
CAPTCHA_VERIFY_URL = "https://challenges.cloudflare.com/turnstile/v0/siteverify"


def captcha_config():
    origin = signup_origin()
    sitekey = frappe.conf.get("open_practice_turnstile_sitekey")
    secret = frappe.conf.get("open_practice_turnstile_secret")
    if not origin or not sitekey or not secret:
        return None
    hostname = urlsplit(origin).hostname
    fixture = hostname == "127.0.0.1" and frappe.conf.get("open_practice_turnstile_fixture") == 1
    if not fixture and re.fullmatch(r"[123]x0{15,}[A-Z]{2}", secret):
        return None
    url = "http://127.0.0.1:8014/siteverify" if fixture else CAPTCHA_VERIFY_URL
    return sitekey, secret, hostname, url


def _redeem_captcha(token):
    config = captcha_config()
    if not config or not isinstance(token, str) or not 0 < len(token) <= 2048:
        return False
    _, secret, hostname, url = config
    try:
        response = requests.post(url, data={"secret": secret, "response": token}, timeout=5)
        response.raise_for_status()
        verdict = response.json()
    except (requests.RequestException, ValueError):
        return False
    if not (
        isinstance(verdict, dict) and verdict.get("success") is True
        and verdict.get("hostname") == hostname and verdict.get("action") == CAPTCHA_ACTION
    ):
        return False
    # Siteverify's replay detection can lag. Redeem the token once across app workers.
    key = frappe.cache.make_key(f"openpractice:practice-join:captcha:{_digest(token)}")
    return bool(frappe.cache.set(key, 1, nx=True, ex=300))


def qa_site_origin():
    if not practicelab_enabled():
        return None
    origin = str(frappe.conf.get("host_name") or "").rstrip("/")
    if origin == QA_ORIGIN:
        return origin
    try:
        local = urlsplit(origin)
    except ValueError:
        return None
    # Only the disposable site may use plain HTTP, on the literal loopback address.
    if (local.scheme == "http" and re.fullmatch(r"127\.0\.0\.1:[0-9]{1,5}", local.netloc)
            and origin == local.geturl() and not (local.path or local.query or local.fragment)):
        return origin
    return None


def signup_origin():
    if (
        frappe.conf.get("open_practice_account_signup") == 1
        and frappe.db.get_single_value("Website Settings", "disable_signup")
    ):
        return qa_site_origin()
    return None


def domain_signup_enabled():
    return bool(frappe.conf.get("open_practice_domain_signup") == 1 and signup_origin())


def signup_home_page(user):
    from open_practice.frappe_keycloak import configuration

    if not signup_origin() and not configuration():
        return None
    if user == "Guest":
        return "start"
    if frappe.db.get_value("User", user, "user_type") == WEBSITE_USER:
        if ROLE in frappe.get_roles(user):
            return "new-practice"
        if frappe.db.exists(ACCESS, {"member": user}):
            return "my-practices"
    return None


def set_signup_login_destination(login_manager):
    user = login_manager.user
    if user and user != "Guest" and (destination := signup_home_page(user)):
        # Frappe shares its homepage lookup with the native login response.
        # Override that lookup only for this request so "/" keeps its own page.
        frappe.flags.home_page = destination


@frappe.whitelist(methods=["GET"])
def account_destination():
    route = signup_home_page(frappe.session.user)
    return {"route": route if route in ("new-practice", "my-practices") else None}


def _require_qa():
    if origin := signup_origin():
        return origin
    raise frappe.DoesNotExistError


def _require_guest():
    origin = _require_qa()
    if frappe.session.user != "Guest":
        raise frappe.PermissionError
    return origin


def _require_native_guest():
    from open_practice.frappe_keycloak import configuration

    if configuration():
        raise frappe.PermissionError
    return _require_guest()


def require_operator():
    from open_practice.frappe_keycloak import configuration

    if not signup_origin() or not configuration() or OPERATOR_ROLE not in frappe.get_roles():
        raise frappe.PermissionError


def _digest(value):
    return sha256(value.encode("utf-8")).hexdigest()


def _valid_key(value):
    return isinstance(value, str) and HEX_KEY.fullmatch(value) is not None


def _locked_request(request_id):
    return frappe.get_doc(DOCTYPE, request_id, for_update=True)


def normalize_email(email):
    email = email.strip().lower() if isinstance(email, str) else ""
    if not email or len(email) > 140 or validate_email_address(email) != email:
        raise ValueError("Enter a valid work email.")
    return email


def _work_email(email):
    try:
        return normalize_email(email)
    except ValueError as error:
        frappe.throw(str(error))


def _new_website_user(email, redirect, *, creator=False):
    return frappe.get_doc({
        "doctype": "User",
        "email": email,
        "first_name": "Practice administrator" if creator else "Practice provider",
        "enabled": 1,
        "user_type": WEBSITE_USER,
        "redirect_url": redirect,
        "send_welcome_email": 0,
        "roles": [{"role": ROLE}] if creator else [],
    }).insert(ignore_permissions=True)


def _verification_digest(token, purpose):
    return _digest(f"{purpose}:{token}" if purpose else token)


def _queue_verification(email, origin, *, domain_signup=False):

    request_id = _digest(email)
    if not frappe.db.exists(DOCTYPE, request_id):
        frappe.get_doc({"doctype": DOCTYPE, "email": email}).insert(
            ignore_permissions=True, ignore_if_duplicate=True, set_name=request_id,
        )

    request = _locked_request(request_id)
    now = now_datetime()
    if request.sent_at and now < get_datetime(request.sent_at) + RESEND_INTERVAL:
        return
    if not request.window_started_at or now >= get_datetime(request.window_started_at) + SEND_WINDOW:
        request.window_started_at = now
        request.sent_count = 0
    if request.sent_count >= MAX_EMAILS:
        return

    token = token_hex(32)
    link = f"{origin}/start#verify={request_id}.{token}"
    frappe.sendmail(
        recipients=[email],
        subject="Verify your openPractice QA email",
        message=(
            '<p>Confirm your email to join or create a synthetic practice in openPractice QA.</p>'
            f'<p><a href="{link}">Verify work email</a></p>'
            '<p>This link expires after 30 minutes. If you did not request access, you can ignore it.</p>'
        ),
        delayed=True,
        add_unsubscribe_link=0,
    )
    request.token_digest = _verification_digest(token, "domain-signup" if domain_signup else None)
    request.sent_at = now
    request.sent_count += 1
    request.save(ignore_permissions=True)


@frappe.whitelist(allow_guest=True, methods=["POST"])
@rate_limit(limit=10, seconds=600)
def request_signup(email):
    origin = _require_native_guest()
    email = _work_email(email)
    if not frappe.db.exists("User", {"email": email}):
        _queue_verification(email, origin)
    return {"accepted": True}


def _verification_request(request_id, token, *, purpose=None):
    if not _valid_key(request_id) or not _valid_key(token):
        return None
    try:
        request = _locked_request(request_id)
    except frappe.DoesNotExistError:
        return None

    now = now_datetime()
    if (
        not request.token_digest
        or not request.sent_at
        or now >= get_datetime(request.sent_at) + TOKEN_LIFETIME
        or not compare_digest(request.token_digest, _verification_digest(token, purpose))
    ):
        return None
    return request


@frappe.whitelist(allow_guest=True, methods=["POST"])
@rate_limit(limit=20, seconds=600)
def verify_signup(request_id, token):
    _require_native_guest()
    request = _verification_request(request_id, token)
    if not request:
        return {"verified": False}

    signup_path = "/login"
    if not frappe.db.exists("User", {"email": request.email}):
        signup_path = _new_website_user(request.email, NEW_PRACTICE, creator=True)._reset_password()
        request.self_service_creator = 1
    request.verified_at = now_datetime()
    request.token_digest = None
    request.save(ignore_permissions=True)
    return {"verified": True, "next": signup_path}


def _require_domain_signup_guest():
    from open_practice.frappe_keycloak import configuration

    origin = _require_guest()
    if not domain_signup_enabled() or not configuration():
        raise frappe.DoesNotExistError
    return origin


def _can_use_email_link(email, user, request):
    from open_practice.frappe_keycloak import IDENTITY

    return bool(
        request and request.email_link_user_created_at
        and get_datetime(request.email_link_user_created_at) == get_datetime(user.creation)
        and user.enabled and user.user_type == WEBSITE_USER
        and {row.role for row in user.roles} == {ROLE}
        and not frappe.db.exists(IDENTITY, {"local_user": email})
        and not frappe.db.exists(ACCESS, {"member": email})
    )


@frappe.whitelist(methods=["POST"])
def associate_signup_domain(practice, verified_domain):
    """Register a domain after the QA operator confirms the existing practice owns it."""
    require_operator()
    if not domain_signup_enabled():
        raise frappe.PermissionError
    domain = organization_email_domain(_work_email(f"verification@{verified_domain}"))
    if not domain:
        frappe.throw("Use an organization-owned email domain for practice matching.")
    record = frappe.get_doc(PRACTICE, practice, for_update=True)
    if domain != _work_email(record.practice_admin).rsplit("@", 1)[1]:
        frappe.throw("The verified domain must match the practice administrator’s work email.")
    if record.signup_domain == domain:
        return {"domain": domain}
    if record.signup_domain or frappe.db.exists(PRACTICE, {"signup_domain": domain}):
        frappe.throw("The practice or domain already has a signup association.")
    record.signup_domain = domain
    record.save(ignore_permissions=True)
    return {"domain": domain}


def registered_signup_practice(email):
    domain = organization_email_domain(email)
    return frappe.db.exists(PRACTICE, {"signup_domain": domain}) if domain else None


@frappe.whitelist(allow_guest=True, methods=["POST"])
@rate_limit(limit=10, seconds=600)
def start_domain_signup(email):
    origin = _require_domain_signup_guest()
    email = _work_email(email)
    user_name = frappe.db.get_value("User", {"email": email}, "name")
    if user_name:
        request = frappe.db.get_value(DOCTYPE, _digest(email), ("email_link_user_created_at",), as_dict=True)
        if not _can_use_email_link(email, frappe.get_doc("User", user_name), request):
            return {"keycloak": True}

    _queue_verification(email, origin, domain_signup=True)
    return {"keycloak": False}


@frappe.whitelist(allow_guest=True, methods=["POST"])
@rate_limit(limit=20, seconds=600)
def verify_domain_signup(request_id, token):
    _require_domain_signup_guest()
    request = _verification_request(request_id, token, purpose="domain-signup")
    if not request:
        return {"verified": False}

    email = request.email
    user_name = frappe.db.get_value("User", {"email": email}, "name")
    if user_name:
        user = frappe.get_doc("User", user_name)
        if not _can_use_email_link(email, user, request):
            return {"verified": False}
    else:
        user = _new_website_user(email, NEW_PRACTICE, creator=True)
        request.self_service_creator = 1
        request.email_link_user_created_at = user.creation

    request.verified_at = now_datetime()
    request.token_digest = None
    request.save(ignore_permissions=True)
    frappe.flags.open_practice_email_link_user = user.name
    frappe.local.login_manager.login_as(user.name)
    destination = "/" if frappe.db.exists(PRACTICE, {"practice_admin": user.name}) else "/start?verified=1"
    return {"verified": True, "next": destination}


@frappe.whitelist(methods=["POST"])
@rate_limit(limit=10, seconds=600)
def request_practice_join(contact_email, captcha_token=None):
    from open_practice.frappe_practice_onboarding import verified_practice_email

    origin = _require_qa()
    sender = verified_practice_email()
    if not sender:
        raise frappe.PermissionError
    recipient = _work_email(contact_email)
    if not _redeem_captcha(captcha_token):
        return {"accepted": False}

    contact = frappe.db.get_value("User", {"email": recipient, "enabled": 1}, "name")
    if contact and contact != frappe.session.user and frappe.db.exists(PRACTICE, {"practice_admin": contact}):
        frappe.sendmail(
            recipients=[recipient], subject="Request to join your openPractice QA practice",
            message=(
                f"<p>{escape(sender)} verified their email and requested access to your practice.</p>"
                f'<p><a href="{origin}/my-practices">Open My Practices</a> to invite this email if approved.</p>'
            ),
            delayed=True, add_unsubscribe_link=0,
        )
    return {"accepted": True}


@frappe.whitelist(methods=["POST"])
def invite_provider(practice, email):
    origin = _require_qa()
    owner = frappe.session.user
    if not isinstance(practice, str) or owner == "Guest" or frappe.db.get_value(PRACTICE, practice, "practice_admin") != owner:
        raise frappe.PermissionError
    email = _work_email(email)
    if email == owner:
        frappe.throw("You already own this practice.")

    identifier = _digest(f"{practice}\n{email}")
    if not frappe.db.exists(ACCESS, identifier):
        frappe.get_doc({"doctype": ACCESS, "practice": practice, "email": email}).insert(
            ignore_permissions=True, ignore_if_duplicate=True, set_name=identifier,
        )
    record = frappe.get_doc(ACCESS, identifier, for_update=True)
    now = now_datetime()
    if record.token_digest and record.expires_at and now < get_datetime(record.expires_at):
        return {"invited": True}
    if record.member:
        from open_practice.frappe_keycloak import IDENTITY, configuration

        if not configuration() or frappe.db.exists(IDENTITY, {"local_user": record.member}):
            return {"invited": True}
    token = token_hex(32)
    link = f"{origin}/start#join={identifier}.{token}"
    frappe.sendmail(
        recipients=[email], subject="Join a practice in openPractice QA",
        message='<p>You can use this invitation to sign in as a provider for a synthetic practice.</p>'
                f'<p><a href="{link}">Review practice invitation</a></p>'
                '<p>The invitation expires in 24 hours.</p>',
        delayed=True, add_unsubscribe_link=0,
    )
    record.token_digest = _digest(token)
    record.expires_at = now + INVITE_LIFETIME
    record.save(ignore_permissions=True)
    return {"invited": True}


def _provider_invitation(request_id, token):
    if not _valid_key(request_id) or not _valid_key(token):
        return None
    try:
        record = frappe.get_doc(ACCESS, request_id, for_update=True)
    except frappe.DoesNotExistError:
        return None
    if (not record.token_digest or not record.expires_at
            or now_datetime() >= get_datetime(record.expires_at)
            or not compare_digest(record.token_digest, _digest(token))):
        return None
    return record if frappe.db.exists(PRACTICE, record.practice) else None


def _provider_destination(record):
    return "/my-practices?" + urlencode({"practice": record.practice})


def _join_provider(record, user):
    record.member = user
    record.token_digest = None
    record.save(ignore_permissions=True)
    return _provider_destination(record)


@frappe.whitelist(allow_guest=True, methods=["POST"])
@rate_limit(limit=20, seconds=600)
def accept_provider_invite(request_id, token):
    _require_qa()
    record = _provider_invitation(request_id, token)
    if not record:
        return {"status": "expired"}

    from open_practice.frappe_keycloak import IDENTITY, configuration

    viewer = frappe.session.user
    account = frappe.db.get_value("User", {"email": record.email}, "name")
    keycloak = bool(configuration())
    if record.member and (not keycloak or record.member != account):
        return {"status": "expired"}
    if viewer == "Guest":
        if keycloak:
            return {"status": "sign_in", "email": record.email, "keycloak": True}
        if account:
            return {"status": "sign_in", "email": record.email}
    if viewer != "Guest" and viewer != account:
        return {"status": "different_account"}
    if keycloak and not frappe.db.exists(IDENTITY, {"local_user": viewer}):
        return {"status": "use_keycloak"}

    if account:
        return {"status": "joined", "next": _join_provider(record, account)}
    user = _new_website_user(record.email, _provider_destination(record))
    _join_provider(record, user.name)
    return {"status": "joined", "next": user._reset_password()}


@frappe.whitelist(methods=["POST"])
def issue_invite(request_id):
    from open_practice.frappe_keycloak import configuration

    require_operator()
    if not _valid_key(request_id):
        frappe.throw("Choose a verified signup request.")
    request = _locked_request(request_id)
    if not request.verified_at:
        frappe.throw("The work email must be verified before sending an invitation.")
    keycloak = configuration()
    now = now_datetime()
    if request.invited_at and not (
        request.keycloak_invite_digest
        and now >= get_datetime(request.invited_at) + INVITE_LIFETIME
    ):
        return {"issued": True}
    if frappe.db.exists("User", {"email": request.email}):
        return {"issued": False}
    token = token_hex(32)
    link = f"{keycloak[0]}/start#invite={request_id}.{token}"
    frappe.sendmail(
        recipients=[request.email],
        subject="Your openPractice QA invitation",
        message=(
            '<p>Accept your invitation to set up a practice in openPractice QA.</p>'
            f'<p><a href="{link}">Accept invitation</a></p>'
            '<p>This link expires after 24 hours.</p>'
        ),
        delayed=True,
        add_unsubscribe_link=0,
    )
    request.keycloak_invite_digest = _digest(token)

    request.invited_at = now
    request.invited_by = frappe.session.user
    request.save(ignore_permissions=True)
    return {"issued": True}


def pending_invites():
    require_operator()
    request = frappe.qb.DocType(DOCTYPE)
    user = frappe.qb.DocType("User")
    eligible = (
        frappe.qb.from_(request)
        .left_join(user).on(request.email == user.email)
        .select(request.name, request.email, request.verified_at)
        .where(request.verified_at.isnotnull() & user.name.isnull())
    )
    requests = (
        eligible.where(request.invited_at.isnull())
        .orderby(request.verified_at).limit(50).run(as_dict=True)
    )
    if len(requests) < 50:
        requests.extend(
            eligible.where(
                request.keycloak_invite_digest.isnotnull()
                & (request.invited_at <= now_datetime() - INVITE_LIFETIME)
            )
            .orderby(request.invited_at).limit(50 - len(requests)).run(as_dict=True)
        )
    return requests
