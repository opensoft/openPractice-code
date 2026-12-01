"""Microsoft device authorization for the two dedicated Teams QA actors."""

import base64
import json
from time import time
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen
from uuid import UUID


SCOPE = "Schedule.ReadWrite.All"
DEVICE_PAGE = "https://www.microsoft.com/devicelogin"


class DeviceSignInError(RuntimeError):
    pass


def actor(settings, role):
    return settings["workers"][{"manager": "RN-02", "float": "RN-03"}[role]]


def _post(settings, endpoint, values):
    tenant, app = (str(UUID(settings[key])) for key in ("tenant", "app"))
    url = f"https://login.microsoftonline.com/{tenant}/oauth2/v2.0/{endpoint}"
    data = urlencode({"client_id": app, **values}).encode()
    try:
        with urlopen(Request(url, data=data), timeout=10) as response:
            return json.load(response)
    except HTTPError as exc:
        with exc:
            try:
                code = json.load(exc).get("error")
            except (ValueError, AttributeError):
                code = None
        if endpoint == "token" and code in ("authorization_pending", "slow_down"):
            return {"pending": True, "slow_down": code == "slow_down"}
        if endpoint == "token" and code in ("access_denied", "authorization_declined", "expired_token"):
            raise DeviceSignInError("Microsoft sign-in was declined or expired. Start T-13 again.") from None
        raise DeviceSignInError("Microsoft could not complete QA sign-in.") from None


def begin(settings, role):
    result = _post(settings, "devicecode", {"scope": f"https://graph.microsoft.com/{SCOPE}"})
    return {
        "role": role, "code": result["user_code"], "secret": result["device_code"],
        "expires": time() + result["expires_in"], "interval": max(5, result.get("interval", 5)),
        "poll_at": time(),
    }


def authorization(state, settings):
    role = state["role"]
    return {"role": role, "account": settings["accounts"][role],
            "code": state["code"], "url": DEVICE_PAGE}


def _check_token(token, settings, role):
    # Microsoft issued the access token directly over HTTPS, never through the browser.
    segment = token.split(".")[1]
    claims = json.loads(base64.urlsafe_b64decode(segment + "=" * (-len(segment) % 4)))
    if (claims.get("tid") != settings["tenant"] or claims.get("oid") != actor(settings, role)
            or (claims.get("azp") or claims.get("appid")) != settings["app"]
            or claims.get("aud") not in ("https://graph.microsoft.com", "00000003-0000-0000-c000-000000000000")
            or SCOPE not in claims.get("scp", "").split() or claims.get("exp", 0) < time() + 180):
        raise DeviceSignInError("Sign in with the displayed synthetic Teams QA account.")
    return token


def poll(settings, state):
    now = time()
    if now >= state["expires"]:
        raise DeviceSignInError("Microsoft sign-in expired. Start T-13 again.")
    if now < state["poll_at"]:
        return None
    result = _post(settings, "token", {
        "grant_type": "urn:ietf:params:oauth:grant-type:device_code", "device_code": state["secret"],
    })
    if result.get("pending"):
        if result.get("slow_down"):
            state["interval"] += 5
        state["poll_at"] = time() + state["interval"]
        return None
    return _check_token(result["access_token"], settings, state["role"])
