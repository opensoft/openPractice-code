"""Owner-initiated provisioning on a dedicated synthetic QA site pair."""

import time
from uuid import UUID, uuid4

import frappe
from requests.exceptions import RequestException

from . import openchart_sites as sites
from .ehr_admission import check, locked, pair_id
from .ehr_history import fingerprint
from .ehr_transport import config, exchange, require
from .ehr_workspace import VERSION, create, save_sample, seal, unpack, workspace
from .frappe_practice_onboarding import DOCTYPE, require_admin


def _owned_draft(name, *, lock):
    practice = frappe.get_doc(DOCTYPE, name, for_update=lock)
    if practice.practice_admin != frappe.session.user:
        raise frappe.PermissionError
    return practice


def _ref(cfg, practice):
    return fingerprint([pair_id(cfg), practice.name, practice.request_id])


def _configured():
    return (frappe.conf.get("ehr_exchange") or {}).get("workspace_mode") == "synthetic-qa"


def dashboard(practice):
    if practice["role"] != "Owner":
        return None
    if sites.enabled():
        row = sites.read(_owned_draft(practice["name"], lock=False))
        return row["state"] if row else "available"
    if not _configured():
        return None
    try:
        cfg = config("practice", include_workspace=False)
        doc = _owned_draft(practice["name"], lock=False)
        row = workspace(cfg)
        if not row:
            return "available"
        return "connected" if row.practice_ref == _ref(cfg, doc) else "unavailable"
    except (ValueError, KeyError, frappe.db.ProgrammingError):
        return "unavailable"


def _activate(cfg, ref, row, action, *, owner=None):
    actor = fingerprint([pair_id(cfg), owner or frappe.session.user])
    message = dict(practice=ref, actor=actor, nonce=uuid4().hex, timestamp=int(time.time()),
                   action=action, workspace=row.workspace_id if row else None)
    packet = seal(cfg, "request", message)
    reply = unpack(cfg, "reply", exchange(cfg, ref, VERSION, packet, workspace=True))
    check(reply["request"] == message and str(UUID(reply["workspace"])) == reply["workspace"])
    locked(cfg).current()
    if action == "start":
        check(reply["sample"] is None)
        create(cfg, ref, reply["workspace"], actor)
    else:
        check(row.workspace_id == reply["workspace"] == reply["sample"]["uid"])
        save_sample(cfg, row, reply["sample"])


@frappe.whitelist(methods=["POST"])
def start(practice):
    require_admin()
    if not (_configured() or sites.enabled()) or not isinstance(practice, str) or not practice:
        raise frappe.PermissionError
    doc = _owned_draft(practice, lock=True)
    if sites.enabled():
        return sites.reserve(doc)
    cfg = config("practice", include_workspace=False)
    ref = _ref(cfg, doc)
    try:
        row = workspace(cfg, lock=True)
        check(not row or row.practice_ref == ref, "workspace_conflict")
        if not row:
            _activate(cfg, ref, row, "start")
    except (ValueError, RequestException, KeyError, TypeError):
        frappe.throw("Could not confirm your openChart workspace. Retry or contact your QA administrator.")
    return {"connected": True}


@frappe.whitelist(methods=["POST"])
def status(practice):
    require_admin()
    if not sites.enabled() or not isinstance(practice, str) or not practice:
        raise frappe.PermissionError
    return sites.read(_owned_draft(practice, lock=False)) or {"state": "available", "connected": False}


@frappe.whitelist(methods=["POST"])
def prepare_synthetic_visit(practice):
    """One rehearsal encounter, for the site's designated billing operator only."""
    from .site import require_test_site

    require_test_site()
    cfg = config("practice", include_workspace=False)
    require(cfg)
    check((_configured() or sites.enabled()) and frappe.conf.get("open_practice_novitas_roster_mode", "rehearsal") == "rehearsal")
    check(isinstance(practice, str) and practice)
    doc = frappe.get_doc(DOCTYPE, practice, for_update=True)
    check(frappe.conf.get("open_practice_novitas_registry") is None
          and frappe.conf.get("open_practice_novitas_payer_party") is None, "workspace_disabled")
    row = workspace(cfg, lock=True)
    check(row and row.practice_ref == _ref(cfg, doc), "workspace_conflict")
    _activate(cfg, row.practice_ref, row, "sample")
    return {"encounter": "SYN-" + row.workspace_id}
