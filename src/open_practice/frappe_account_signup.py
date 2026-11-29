"""Synthetic QA signup and operator approval."""

from datetime import timedelta
from hashlib import sha256
from hmac import compare_digest
import re
from secrets import token_hex

import frappe
from frappe.rate_limiter import rate_limit
from frappe.utils import get_datetime, now_datetime, validate_email_address

from open_practice.frappe_practice_onboarding import ROLE
from open_practice.frappe_session_desk import enabled as practicelab_enabled


DOCTYPE = "OpenPractice Signup Request"
QA_ORIGIN = "https://openpractice.opensoft.dev"
OPERATOR_ROLE = "System Manager"
HEX_KEY = re.compile(r"[0-9a-f]{64}")
TOKEN_LIFETIME = timedelta(minutes=30)
RESEND_INTERVAL = timedelta(minutes=2)
SEND_WINDOW = timedelta(days=1)
MAX_EMAILS = 5


def qa_site_origin():
    if not practicelab_enabled():
        return None
    origin = str(frappe.conf.get("host_name") or "").rstrip("/")
    if origin == QA_ORIGIN or re.fullmatch(r"http://127\.0\.0\.1:[0-9]{1,5}", origin):
        return origin
    return None


def signup_origin():
    if (
        frappe.conf.get("open_practice_account_signup") == 1
        and frappe.db.get_single_value("Website Settings", "disable_signup")
    ):
        return qa_site_origin()
    return None


def signup_home_page(user):
    if user != "Guest":
        return None
    from open_practice.frappe_keycloak import configuration

    if configuration() or signup_origin():
        return "start"
    return None


def require_operator():
    if not signup_origin() or frappe.session.user == "Guest" or OPERATOR_ROLE not in frappe.get_roles():
        raise frappe.PermissionError


def _require_guest():
    origin = signup_origin()
    if not origin:
        raise frappe.DoesNotExistError
    if frappe.session.user != "Guest":
        raise frappe.PermissionError
    return origin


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


@frappe.whitelist(allow_guest=True, methods=["POST"])
@rate_limit(limit=10, seconds=600)
def request_signup(email):
    origin = _require_guest()
    try:
        email = normalize_email(email)
    except ValueError as error:
        frappe.throw(str(error))

    accepted = {"accepted": True}
    if frappe.db.exists("User", {"email": email}):
        return accepted

    request_id = _digest(email)
    if not frappe.db.exists(DOCTYPE, request_id):
        frappe.get_doc({"doctype": DOCTYPE, "email": email}).insert(
            ignore_permissions=True, ignore_if_duplicate=True, set_name=request_id,
        )

    request = _locked_request(request_id)
    now = now_datetime()
    if request.verified_at or (
        request.sent_at and now < get_datetime(request.sent_at) + RESEND_INTERVAL
    ):
        return accepted
    if not request.window_started_at or now >= get_datetime(request.window_started_at) + SEND_WINDOW:
        request.window_started_at = now
        request.sent_count = 0
    if request.sent_count >= MAX_EMAILS:
        return accepted

    token = token_hex(32)
    link = f"{origin}/start#verify={request_id}.{token}"
    frappe.sendmail(
        recipients=[email],
        subject="Verify your openPractice QA email",
        message=(
            '<p>Confirm your work email to request an openPractice QA invitation.</p>'
            f'<p><a href="{link}">Verify work email</a></p>'
            '<p>This link expires after 30 minutes. If you did not request access, you can ignore it.</p>'
        ),
        delayed=True,
        add_unsubscribe_link=0,
    )
    request.token_digest = _digest(token)
    request.sent_at = now
    request.sent_count += 1
    request.save(ignore_permissions=True)
    return accepted


@frappe.whitelist(allow_guest=True, methods=["POST"])
@rate_limit(limit=20, seconds=600)
def verify_signup(request_id, token):
    _require_guest()
    if not _valid_key(request_id) or not _valid_key(token):
        return {"verified": False}
    try:
        request = _locked_request(request_id)
    except frappe.DoesNotExistError:
        return {"verified": False}

    now = now_datetime()
    if (
        request.verified_at
        or not request.token_digest
        or not request.sent_at
        or now >= get_datetime(request.sent_at) + TOKEN_LIFETIME
        or not compare_digest(request.token_digest, _digest(token))
    ):
        return {"verified": False}

    request.verified_at = now
    request.token_digest = None
    request.save(ignore_permissions=True)
    return {"verified": True}


@frappe.whitelist(methods=["POST"])
def issue_invite(request_id):
    from open_practice.frappe_keycloak import INVITE_LIFETIME, configuration

    require_operator()
    if not _valid_key(request_id):
        frappe.throw("Choose a verified signup request.")
    request = _locked_request(request_id)
    if not request.verified_at:
        frappe.throw("The work email must be verified before sending an invitation.")
    keycloak = configuration()
    now = now_datetime()
    if request.invited_at and not (
        keycloak and request.keycloak_invite_digest
        and now >= get_datetime(request.invited_at) + INVITE_LIFETIME
    ):
        return {"issued": True}
    if frappe.db.exists("User", {"email": request.email}):
        return {"issued": False}
    if keycloak:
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
    else:
        _invite_native_user(request.email)

    request.invited_at = now
    request.invited_by = frappe.session.user
    request.save(ignore_permissions=True)
    return {"issued": True}


def _invite_native_user(email):
    user = frappe.get_doc({
        "doctype": "User",
        "email": email,
        "first_name": "Practice administrator",
        "enabled": 1,
        "user_type": "Website User",
        "redirect_url": "/new-practice",
        "send_welcome_email": 0,
        "roles": [{"role": ROLE}],
    }).insert(ignore_permissions=True)
    user.flags.delay_emails = True
    user.send_welcome_mail_to_user()


def pending_invites():
    from open_practice.frappe_keycloak import INVITE_LIFETIME, configuration

    require_operator()
    fields = ["name", "email", "verified_at"]
    requests = frappe.get_all(
        DOCTYPE,
        filters={"verified_at": ["is", "set"], "invited_at": ["is", "not set"]},
        fields=fields,
        order_by="verified_at asc",
        limit=50,
    )
    if len(requests) < 50 and configuration():
        requests.extend(frappe.get_all(
            DOCTYPE,
            filters={
                "verified_at": ["is", "set"],
                "keycloak_invite_digest": ["is", "set"],
                "invited_at": ["<=", now_datetime() - INVITE_LIFETIME],
            },
            fields=fields,
            order_by="invited_at asc",
            limit=50 - len(requests),
        ))
    return requests
