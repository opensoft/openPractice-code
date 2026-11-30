"""Synthetic QA account signup and practice-scoped provider invitations."""

from datetime import timedelta
from hashlib import sha256
from hmac import compare_digest
import re
from secrets import token_hex
from urllib.parse import urlencode

import frappe
from frappe.rate_limiter import rate_limit
from frappe.utils import get_datetime, now_datetime, validate_email_address

from open_practice.frappe_practice_onboarding import DOCTYPE as PRACTICE, ROLE, SIGNUP_REQUEST
from open_practice.frappe_session_desk import enabled as practicelab_enabled


DOCTYPE = SIGNUP_REQUEST
ACCESS = "OpenPractice Practice Access"
QA_ORIGIN = "https://openpractice.opensoft.dev"
HEX_KEY = re.compile(r"[0-9a-f]{64}")
TOKEN_LIFETIME = timedelta(minutes=30)
INVITE_LIFETIME = timedelta(days=1)
RESEND_INTERVAL = timedelta(minutes=2)
SEND_WINDOW = timedelta(days=1)
MAX_EMAILS = 5


def signup_origin():
    if not practicelab_enabled() or frappe.conf.get("open_practice_account_signup") != 1:
        return None
    origin = str(frappe.conf.get("host_name") or "").rstrip("/")
    if origin == QA_ORIGIN or re.fullmatch(r"http://127\.0\.0\.1:[0-9]{1,5}", origin):
        if frappe.db.get_single_value("Website Settings", "disable_signup"):
            return origin
    return None


def signup_home_page(user):
    if not signup_origin():
        return None
    if user == "Guest":
        return "start"
    if frappe.db.get_value("User", user, "user_type") == "Website User":
        if ROLE in frappe.get_roles(user):
            return "new-practice"
        if frappe.db.exists(ACCESS, {"member": user}):
            return "my-practices"
    return None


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


def _digest(value):
    return sha256(value.encode("utf-8")).hexdigest()


def _valid_key(value):
    return isinstance(value, str) and HEX_KEY.fullmatch(value) is not None


def _locked_request(request_id):
    return frappe.get_doc(DOCTYPE, request_id, for_update=True)


def _work_email(email):
    if isinstance(email, str):
        email = email.strip().lower()
        if email and len(email) <= 140 and validate_email_address(email) == email:
            return email
    frappe.throw("Enter a valid work email.")


def _new_website_user(email, redirect, *, creator=False):
    return frappe.get_doc({
        "doctype": "User",
        "email": email,
        "first_name": "Practice administrator" if creator else "Practice provider",
        "enabled": 1,
        "user_type": "Website User",
        "redirect_url": redirect,
        "send_welcome_email": 0,
        "roles": [{"role": ROLE}] if creator else [],
    }).insert(ignore_permissions=True)


@frappe.whitelist(allow_guest=True, methods=["POST"])
@rate_limit(limit=10, seconds=600)
def request_signup(email):
    origin = _require_guest()
    email = _work_email(email)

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
    if request.sent_at and now < get_datetime(request.sent_at) + RESEND_INTERVAL:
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
            '<p>Confirm your work email to create a synthetic practice in openPractice QA.</p>'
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
        not request.token_digest
        or not request.sent_at
        or now >= get_datetime(request.sent_at) + TOKEN_LIFETIME
        or not compare_digest(request.token_digest, _digest(token))
    ):
        return {"verified": False}

    signup_path = "/login"
    if not frappe.db.exists("User", {"email": request.email}):
        signup_path = _new_website_user(request.email, "/new-practice", creator=True)._reset_password()
        request.self_service_creator = 1
    request.verified_at = now
    request.token_digest = None
    request.save(ignore_permissions=True)
    return {"verified": True, "next": signup_path}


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
    if record.member or (record.expires_at and now < get_datetime(record.expires_at)):
        return {"invited": True}
    token = token_hex(32)
    link = f"{origin}/start#join={identifier}.{token}"
    frappe.sendmail(
        recipients=[email], subject="Join a practice in openPractice QA",
        message=f'<p>You have been invited to join a synthetic practice as a provider.</p>'
                f'<p><a href="{link}">Review practice invitation</a></p>'
                '<p>The invitation expires in 24 hours.</p>',
        delayed=True, add_unsubscribe_link=0,
    )
    record.token_digest = _digest(token)
    record.expires_at = now + INVITE_LIFETIME
    record.save(ignore_permissions=True)
    return {"invited": True}


@frappe.whitelist(allow_guest=True, methods=["POST"])
@rate_limit(limit=20, seconds=600)
def accept_provider_invite(request_id, token):
    _require_qa()
    invalid = {"status": "expired"}
    if not _valid_key(request_id) or not _valid_key(token):
        return invalid
    try:
        record = frappe.get_doc(ACCESS, request_id, for_update=True)
    except frappe.DoesNotExistError:
        return invalid
    if (record.member or not record.token_digest or not record.expires_at
            or now_datetime() >= get_datetime(record.expires_at)
            or not compare_digest(record.token_digest, _digest(token))):
        return invalid
    if not frappe.db.exists(PRACTICE, record.practice):
        return invalid

    viewer = frappe.session.user
    account = frappe.db.get_value("User", {"email": record.email}, "name")
    if viewer == "Guest" and account:
        return {"status": "sign_in", "email": record.email}
    if viewer != "Guest" and viewer != account:
        return {"status": "different_account"}

    destination = "/my-practices?" + urlencode({"practice": record.practice})
    if not account:
        user = _new_website_user(record.email, destination)
        account = user.name
        destination = user._reset_password()
    record.member = account
    record.token_digest = None
    record.save(ignore_permissions=True)
    return {"status": "joined", "next": destination}
