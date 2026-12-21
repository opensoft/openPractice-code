"""Keycloak portal entry for a Frappe host. No route is registered by this module."""

from dataclasses import dataclass, field
from html import escape
import re
from typing import Callable
from urllib.parse import urlencode

import frappe
import jwt
import requests
from werkzeug.wrappers import Response

from .frappe_login import PortalLogin
from .identity import Principal
from .workflows import Held


_METHOD = re.compile(r"/api/method/[a-zA-Z_]\w*(?:\.[a-zA-Z_]\w*)+", re.ASCII)
_PRIVATE = {"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"}


def _redirect(location):
    return Response("", status=303, headers={**_PRIVATE, "Location": location})


@dataclass(frozen=True, slots=True)
class PortalEntry:
    """Mount entry, begin and callback together behind the site's own enablement check."""

    login: PortalLogin
    landing: str
    read_secret: Callable[[], str] = field(repr=False)
    prepare_view: Callable[[Principal], None]

    def __post_init__(self):
        if not (_METHOD.fullmatch(self.landing) and _METHOD.fullmatch(self.login.callback)
                and self.login.callback.endswith(".callback")):
            raise ValueError("Use a fixed Frappe callback and landing method.")

    @property
    def button(self):
        begin = self.login.callback.removesuffix(".callback") + ".begin"
        return f'<a role="button" href="{begin}">Sign in with Keycloak</a>'

    @property
    def logout_link(self):
        """Keycloak confirms sign-out and returns to this portal's public entry."""
        entry = self.login.callback.removesuffix(".callback") + ".entry"
        query = urlencode({"client_id": self.login.provider.client,
                           "post_logout_redirect_uri": self.login.origin + entry})
        url = self.login.provider.issuer + "/protocol/openid-connect/logout?" + query
        return f'<a href="{escape(url)}">Finish signing out of Keycloak</a>'

    def _page(self, title, status):
        help_text = "<p>Contact your practice for help signing in.</p>" if status == 403 else ""
        return Response(
            '<!doctype html><html lang="en"><meta name="viewport" content="width=device-width">'
            f'<title>{title}</title><main><h1>{title}</h1>{self.button}{help_text}</main></html>',
            status=status, mimetype="text/html", headers={
                **_PRIVATE,
                "Content-Security-Policy": "default-src 'none'; form-action 'self'; "
                                           "base-uri 'none'; frame-ancestors 'none'",
            },
        )

    def entry(self):
        return self._page("Sign in to openPractice", 200)

    def begin(self):
        return _redirect(self.login.begin())

    def callback(self, state, code, error):
        """Return to a fixed destination. The host authorizes each view independently."""
        try:
            person = self.login.complete(state, code, error, read_secret=self.read_secret)
        except (Held, requests.RequestException, jwt.PyJWTError, OSError, ValueError, KeyError, TypeError):
            frappe.db.rollback()
            return self._page("Sign-in unavailable", 403)
        try:
            self.prepare_view(person)
        except Held:
            frappe.db.rollback()
            return self._page("Sign-in unavailable", 403)
        frappe.db.commit()
        return _redirect(self.landing)
