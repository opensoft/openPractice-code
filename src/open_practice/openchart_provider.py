"""Clinician-access-v1. The practice site owns current provider membership."""

import json
import re
from secrets import token_hex
from time import time

import frappe

from .ehr_admission import check, pair_id
from .ehr_transport import config, decode_wire, require, response
from .ehr_workspace import seal, unpack
from .frappe_account_signup import ACCESS, PRACTICE, _digest
from .frappe_keycloak import IDENTITY, configuration
from .openchart_access import eligible, same_launch, site_origin
from .openchart_sites import enabled, reference

VERSION = "1.0"
REQUEST = "clinician-access-v1/request"
REPLY = "clinician-access-v1/reply"


def _binding(practice, user):
    if (not enabled() or not frappe.conf.get("openchart_clinician_sso") or not configuration()
            or user in (None, "Guest", "Administrator") or not isinstance(practice, str) or not practice):
        return None
    if not frappe.db.exists(ACCESS, {"practice": practice, "member": user}):
        return None
    doc = frappe.get_doc(PRACTICE, practice)
    rows = frappe.db.sql(
        """SELECT request_ref,hostname,pair FROM ehr_chart_site
           WHERE request_ref=%s AND setup_name=%s AND state='connected'""",
        (reference(doc), doc.name), as_dict=True,
    )
    identity = frappe.db.get_value(IDENTITY, {"local_user": user, "issuer": configuration()[1]}, "name")
    if not eligible(active=frappe.db.get_value("User", user, "enabled"), member=True,
                    bound=identity, connected=len(rows) == 1 and rows[0].pair):
        return None
    return rows[0], identity, doc.legal_entity_name


def available(practice):
    return bool(_binding(practice, frappe.session.user))


def _key(ticket):
    return frappe.cache.make_key("openpractice:chart-intent:" + _digest(ticket))


@frappe.whitelist(methods=["POST"])
def launch(practice):
    binding = _binding(practice, frappe.session.user)
    if not binding:
        raise frappe.PermissionError
    row, identity, _ = binding
    ticket = token_hex(32)
    frappe.cache.set(_key(ticket), json.dumps(dict(identity=identity, pair=row.pair)), ex=120)
    return {"location": site_origin(row) + "/api/method/open_chart.clinician_sso.begin?launch=" + ticket}


@frappe.whitelist(methods=["POST"])
def confirm(uid, version, wire):
    cfg = config("practice", include_workspace=False)
    require(cfg, integration=True)
    check(enabled() and uid == pair_id(cfg) and version == VERSION)
    request = unpack(cfg, REQUEST, decode_wire(wire))
    check(set(request) == {"identity", "nonce", "timestamp", "launch"})
    identity = request["identity"]
    check(re.fullmatch("[a-f0-9]{64}", identity) and abs(time() - request["timestamp"]) <= 60)
    setup = frappe.db.sql("SELECT setup_name FROM ehr_chart_site WHERE pair=%s AND state='connected'", (uid,))
    check(len(setup) == 1)
    user = frappe.db.get_value(IDENTITY, identity, "local_user")
    binding = _binding(setup[0][0], user)
    check(binding and binding[0].pair == uid and binding[1] == identity, "not_authorized")
    ticket = request["launch"]
    if ticket is not None:
        check(re.fullmatch("[a-f0-9]{64}", ticket))
        raw = frappe.cache.getdel(_key(ticket))
        check(raw and same_launch(json.loads(raw), identity, uid), "not_authorized")
    return response(seal(cfg, REPLY, dict(request=request, practice=binding[2], setup=setup[0][0])))
