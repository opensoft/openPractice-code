"""Synthetic partner with its own code flow. No token or session crosses into practice."""

import logging
import time
from pathlib import Path
from secrets import token_urlsafe

from werkzeug.utils import redirect
from werkzeug.wrappers import Request, Response

from open_practice.staff_oidc import APP, ERRORS, PARTNER, exchange, oauth, require

client = Path("/home/frappe/.test17/hospital-client").read_text()
log = logging.getLogger("hospital-sign-in")
log.setLevel(logging.INFO)
log.addHandler(logging.FileHandler("/home/frappe/.test17/hospital-decisions.log"))
pending = {}
sessions = {}
origin = "https://hospital.test:8100"
cookie = "__Host-hospital"
entry = APP + "/api/method/open_practice.staff_sso.hospital"


@Request.application
def application(request):
    handle = request.cookies.get(cookie)
    if request.host != "hospital.test:8100":
        return Response(status=400)
    if request.path == "/callback":
        try:
            expires, flow = pending.pop(handle)
            require(expires > time.time() and flow["state"] == request.args.get("state"))
            claims = exchange(flow, request.args.get("code"), client)
            handle = token_urlsafe(32)
            sessions[handle] = claims["exp"]
            log.info("hospital signed in")
            response = redirect("/")
        except ERRORS:
            log.info("hospital denied")
            return Response("Please sign in again.", status=403)
    elif sessions.get(handle, 0) > time.time():
        response = Response(
            '<h1>Synthetic Hospital</h1><a href="' + entry + '">Open openPractice</a>'
            '<a href="' + entry + '?practice=south">Open South</a>',
            mimetype="text/html",
        )
    else:
        handle = token_urlsafe(32)
        url, flow = oauth(PARTNER, "hospital", origin + "/callback")
        pending[handle] = (time.time() + 180, flow)
        response = redirect(url)
    response.set_cookie(cookie, handle, secure=True, httponly=True, samesite="Lax")
    response.headers["Cache-Control"] = "no-store"
    return response
