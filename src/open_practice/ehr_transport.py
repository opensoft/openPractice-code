"""One installed Frappe peer per site. Configuration is server-owned, never request-derived."""

import re
from base64 import b64decode, b64encode
from urllib.parse import urlsplit

from .ehr_admission import check, pair_id
from .ehr_wire import LIMIT, PINS, Channel, Refused


def config(role):
    import frappe

    cfg = frappe.conf.get("ehr_exchange")
    check(cfg and cfg["role"] == role and cfg["local_site"] == frappe.local.site, "exchange_disabled")
    check(cfg["chart"] != cfg["practice"] and cfg["integration_user"] not in ("Guest", "Administrator"))
    check(cfg["integration_user"] not in cfg["operators"])
    check(cfg["local_site"] != cfg["peer_site"] and cfg["tenant"] and cfg["operators"] is not None)
    return cfg


def require(cfg, integration=False):
    import frappe

    user = frappe.session.user
    check(user not in ("Guest", "Administrator"), "not_authorized")
    if integration:
        check(user == cfg["integration_user"], "not_authorized")
    else:
        check(user in cfg["operators"] and cfg["operator_role"] in frappe.get_roles(user), "not_authorized")


def link_for(cfg, encounter):
    matches = [uid for uid, link in cfg["links"].items() if encounter in link["encounters"]]
    check(len(matches) == 1, "binding_required")
    return matches[0]


def require_link_version(cfg, uid, version, supported):
    """Check the configured link and version before locking or decoding a receipt."""
    check(isinstance(uid, str) and uid in cfg["links"], "binding_required")
    check(isinstance(version, str), "schema_invalid")
    check(re.fullmatch(r"(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)", version), "schema_invalid")
    major = version.partition(".")[0]
    check(any(v.partition(".")[0] == major for v in supported), "unsupported_major_version")
    check(version in supported, "schema_invalid")


def channel(cfg, uid, version, *, dispatching=False):
    require_link_version(cfg, uid, version, PINS)
    link = cfg["links"][uid]
    check(link["billing_access"] in ("active", "revoked", "superseded", "paused"), "not_authorized")

    def access():
        import frappe

        # Read through the current peer lock on site transactions. Never hold
        # that lock while a background sender waits on the opposite site.
        query = "SELECT 1 FROM ehr_revoked WHERE pair=%s AND uid=%s"
        if not dispatching:
            query += " FOR UPDATE"
        state = link["billing_access"]
        if state == "paused":
            return state
        if frappe.db.sql(query, (pair_id(cfg), uid)):
            state = "revoked"
        if state in ("revoked", "superseded") and link.get("historical_withdrawals") is not True:
            return "paused"
        return state

    return Channel(
        tenant=cfg["tenant"],
        chart=cfg["chart"],
        practice=cfg["practice"],
        link=uid,
        chart_patient=link["patient"],
        subscriber=link["subscriber"],
        key=bytes.fromhex(cfg["transport_key"]),
        authorize=access,
        version=version,
        pin=PINS[version],
    )


def decode_wire(value):
    check(isinstance(value, str) and len(value) <= 2 * LIMIT, "schema_invalid")
    try:
        packet = b64decode(value, validate=True)
    except ValueError:
        raise Refused("schema_invalid") from None
    check(len(packet) <= LIMIT + 65, "schema_invalid")
    return packet


def response(packet):
    import frappe

    frappe.local.response.headers = {"Cache-Control": "no-store"}
    return b64encode(packet).decode("ascii")


def exchange(cfg, uid, version, packet, *, patient_link=False, handoff=False, timeout=(3, 12)):
    import requests

    chart = cfg["role"] == "chart"
    target = cfg["peer_site"]
    method = "open_practice.ehr_site.receive" if chart else "open_chart.ehr_site.read"
    if patient_link:
        method = ("open_practice" if chart else "open_chart") + ".ehr_links.receive"
    if handoff:
        check(not chart and not patient_link)
        method = "open_chart.ehr_handoff.receive"
    origin = cfg["origin"]
    url = urlsplit(origin)
    local = (
        url.hostname == "127.0.0.1"
        and target.endswith(".localhost")
        and cfg["local_site"].endswith(".localhost")
    )
    check(not url.username and not url.password and not url.path and not url.query and not url.fragment)
    check((url.scheme == "https" and url.hostname == target) or (local and url.scheme == "http"))
    headers = {"Authorization": "token " + cfg["peer_token"], "Accept": "application/json"}
    if local:
        headers["Host"] = target
    with requests.Session() as client:
        client.trust_env = False
        try:
            result = client.post(
                origin + "/api/method/" + method,
                headers=headers,
                timeout=timeout,
                allow_redirects=False,
                json={"wire": b64encode(packet).decode("ascii"), "uid": uid, "version": version},
            )
        except requests.Timeout:
            raise TimeoutError() from None
        check(result.status_code == 200, "peer_unavailable")
        return decode_wire(result.json()["message"])
