"""Opt-in Frappe screen for authorized portal users and account-free tasks."""

from contextlib import AbstractContextManager
from dataclasses import dataclass
from ipaddress import IPv6Address
import os
from socket import inet_aton, inet_ntoa
from typing import Callable
from urllib.parse import urlsplit

from cryptography.fernet import InvalidToken
import frappe
from werkzeug.wrappers import Response

from open_practice.registry import patients
from open_practice.registry.context import RegistryAccessDenied

from .family_panel import FamilyPanel
from .frappe_site import site_binding
from .identity import Principal
from .views import Context, Screen
from .workflows import Held, Portal, require


PATH = "/api/method/open_practice.patient_portal.web.screen"
COOKIE = "__Host-openpractice-portal-view"
TTL = 900


class FormScreen(Screen):
    action = PATH
    family: FamilyPanel | None = None

    def form(self, label, op, **fields):
        if self.ctx.role != "guest":
            fields["csrf_token"] = self.csrf
        return super().form(label, op, **fields)

    def account_controls(self):
        if self.ctx.role == "patient":
            return self.form("Sign out", "sign_out")
        return ""

    def patient(self, op, data):
        if not self.ctx.signed_in:
            from .sign_in import _controller

            require(op == "home")
            return self.page(_controller().button)
        require(op != "sign")
        family_actions = ("home", "family_review", "family_register", "family_add", "family_undo", "family_withdraw")
        if self.family is not None and not self.ctx.epoch and op in family_actions:
            return self.family.show(self, op, data)
        return super().patient(op, data)


def practice_phones():
    return dict(scheduling_phone=frappe.conf.get("open_practice_scheduling_phone"),
                billing_phone=frappe.conf.get("open_practice_billing_phone"))


def _cookie_host(url):
    host = (urlsplit(url).hostname or "").rstrip(".")
    if ":" in host:
        return IPv6Address(host).compressed
    name = host.encode("idna").decode("ascii").lower()
    try:
        # Browsers also normalize abbreviated and numeric IPv4 addresses.
        return inet_ntoa(inet_aton(name))
    except OSError:
        return name


def _companion_url(origin):
    # Host-only portal cookies accompany requests to every port on that host.
    destination = frappe.conf.get("open_practice_healthlinc_url")
    if not isinstance(destination, str):
        return None
    try:
        host = _cookie_host(destination)
        return destination if host and host != _cookie_host(origin) else None
    except ValueError:
        return None


def response(body, status=200):
    kind = "text/html"
    headers = {"Cache-Control": "private, no-store", "Referrer-Policy": "same-origin",
               "X-Content-Type-Options": "nosniff", "X-Frame-Options": "DENY",
               "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; "
                                          "form-action 'self'; base-uri 'none'; frame-ancestors 'none'"}
    if isinstance(body, tuple):
        filename, kind, body = body
        headers["Content-Disposition"] = f'attachment; filename="{filename}"'
    return Response(body, status=status, headers=headers, mimetype=kind)


def unavailable(code):
    message = "Request unavailable. Return to the portal or contact the practice."
    restart = f'<a href="{PATH}">Return to portal</a>'
    return response(Screen(None, Context("guest"), "", **practice_phones()).page(restart, message), code)


def form_fields(request, origin):
    require(request.method in ("GET", "POST") and not request.query_string)
    if request.method == "GET":
        return {}
    require(request.headers.get("Origin") == origin
            and request.mimetype == "application/x-www-form-urlencoded"
            and 0 < (request.content_length or 0) <= 4096)
    require(all(len(values) == 1 for _, values in request.form.lists()))
    fields = request.form.to_dict()
    require("op" in fields and "guard" in fields)
    return fields


@dataclass(frozen=True, slots=True)
class PortalScreen:
    """The host supplies one transaction, live access decisions and private view storage."""

    origin: str
    command: Callable[[], AbstractContextManager[Portal]]
    scope: Callable[..., Context]
    restore: Callable[[Context, str | None], tuple[str, str]]
    save: Callable[[Context, str, str], None]
    facility: Callable[[Portal, Principal], str]
    form_type: type[FormScreen] = FormScreen
    family: FamilyPanel | None = None

    def _sign_out(self, fields, csrf):
        from frappe.handler import logout
        from .sign_in import _controller

        # This ends a local login, never the patient's enrollment or other devices.
        require(csrf and fields.get("csrf_token") == csrf and set(fields) == {"op", "guard", "csrf_token"})
        with self.command() as api:
            context = self.scope(api, fields=fields)
            require(context.role == "patient")
            _, guard = self.restore(context, frappe.request.cookies.get(COOKIE))
            require(fields["guard"] == guard)
        logout()
        try:
            finish = _controller().logout_link
        except frappe.DoesNotExistError:
            finish = ""
        body = Screen(None, Context("guest"), "", **practice_phones()).page(
            finish,
            "Signed out of openPractice. Keycloak may still be signed in. "
            "Sign out of Keycloak before sharing this browser.",
        )
        answer = response(body)
        answer.delete_cookie(COOKIE, path="/", secure=True, httponly=True, samesite="Strict")
        return answer

    def _retire_guest(self, token, generation):
        # The failed command has rolled back. Lock the current view again
        # and retire only the failed generation. A delayed response must
        # never clear a newer task in the same browser.
        with self.command():
            current = Context("guest")
            restored, guard = self.restore(current, token)
            if restored == token and current.generation == generation:
                current.kind = current.guest = current.generation = ""
                self.save(current, token, guard)

    def dispatch(self):
        request = frappe.request
        if not request.is_secure or self.origin != "https://" + request.host:
            raise frappe.DoesNotExistError
        reset_on_denial = False
        failed_guest = None
        try:
            fields = form_fields(request, self.origin)
            csrf = frappe.sessions.get_csrf_token() if frappe.session.user != "Guest" else ""
            if fields.get("op") == "sign_out":
                return self._sign_out(fields, csrf)
            with self.command() as api:
                context = self.scope(api, fields=fields)
                if context.role == "facility":
                    require(request.method == "GET")
                    return response(self.facility(api, context.identity))
                token, guard = self.restore(context, request.cookies.get(COOKIE))
                # A stale tab must not retire another tab's current task.
                current_task = (fields.get("guard") == guard and fields.get("op") in ("ack", "checkout", "refresh")
                                and fields.get("generation") == context.generation)
                if context.guest and current_task:
                    failed_guest = (token, context.generation)
                reset_on_denial = bool(
                    context.epoch and not api.sql("SELECT 1 FROM access WHERE epoch=?", context.epoch).fetchone()
                )
                view = self.form_type(api, context, guard, verification=api.verification,
                                      healthlinc_url=_companion_url(self.origin),
                                      **practice_phones())
                view.csrf = csrf
                if self.family is not None:
                    view.family = self.family
                result = view.handle(fields)
                api.record_response(result)
                self.save(context, token, guard)
            answer = response(result)
            answer.set_cookie(COOKIE, token, max_age=TTL, secure=True, httponly=True, samesite="Strict", path="/")
            return answer
        except (Held, InvalidToken, RegistryAccessDenied, patients.PatientNotFound, KeyError, ValueError) as error:
            reset_on_denial |= isinstance(error, InvalidToken) and request.method == "GET"
            denied = unavailable(403)
            if failed_guest:
                try:
                    self._retire_guest(*failed_guest)
                except (Held, InvalidToken, RegistryAccessDenied, patients.PatientNotFound, KeyError, ValueError):
                    pass  # View expired or was replaced before cleanup.
                except InterruptedError:
                    return unavailable(503)
            elif reset_on_denial and request.cookies.get(COOKIE):
                denied.delete_cookie(COOKIE, path="/", secure=True, httponly=True, samesite="Strict")
            return denied
        except InterruptedError:
            return unavailable(503)


if os.environ.get("OPEN_PRACTICE_PORTAL_SCREEN") == "1":
    @frappe.whitelist(allow_guest=True, methods=["GET", "POST"])
    def screen(**kwargs):
        site = site_binding("open_practice_portal_screen")
        return site.screen_controller().dispatch()
