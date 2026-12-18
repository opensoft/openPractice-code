"""Signed EB-15 case review. Never obtain current chart content or contact a payer."""

from contextlib import ExitStack, contextmanager

import frappe

from .billing import CHART_SOURCES
from .claim_corrections import correction_work, requested_cases
from .clinical_billing import REVIEW, STAMP, exchange_digest
from .ehr_admission import locked
from .ehr_history import fingerprint
from .ehr_site import _require_evidence
from .ehr_store import SiteLedger
from .ehr_transport import channel, config, link_for, require
from .frozen_837p import load_frozen_json
from .registry.context import RegistryAccessDenied
from .registry.frappe_context import require_staff_session, resolve_staff_actor
from .registry.transport import ApiFault, opaque_id
from .site import _registry_link, registry_binding_fingerprint


BATCH = "OpenPractice Claim Batch"
CASE = "OpenPractice Billing Case"
FIELDS = ["name", "charge_source", "chart_encounter_ref", "chart_revision", "subscriber_ref"]


def _cases(batch):
    frozen = load_frozen_json(batch.frozen_billing)
    if not isinstance(frozen, dict) or STAMP in frozen:
        raise RegistryAccessDenied()
    cases = frappe.get_all(CASE, filters={"claim_batch": batch.name, "docstatus": 1}, fields=FIELDS)
    if (len(cases) != batch.claim_count or len({c["name"] for c in cases}) != len(cases)
            or exchange_digest(cases) != frozen.get("exchange_review_sha256")):
        raise RegistryAccessDenied()
    return {c["name"]: c for c in cases if c.get("charge_source") in CHART_SOURCES}


def _binding(case, batch, rows):
    row = rows.get(case.name)
    if (case.docstatus != 1 or case.claim_batch != batch.name or case.get(STAMP)
            or not row or any(case.get(field) != row[field] for field in FIELDS)):
        raise RegistryAccessDenied()
    case.check_permission("read")


def _route(case):
    cfg = config("practice")
    require(cfg)
    uid = link_for(cfg, case.chart_encounter_ref)
    link = cfg["links"][uid]
    route = link.get("claim_review")
    if not isinstance(route, dict) or link["subscriber"] != case.subscriber_ref:
        raise RegistryAccessDenied()
    try:
        practice = opaque_id(route.get("practice_id"))
        office = opaque_id(route.get("office_id"))
        reviewer = opaque_id(route.get("roster_id"))
    except ApiFault:
        raise RegistryAccessDenied() from None
    return cfg, uid, practice, office, reviewer


def _historical_hint(peer, case):
    # A later withdrawal cannot turn an already recorded correction into withdrawal work.
    return bool(frappe.db.sql(
        """SELECT 1 FROM ehr_evidence e
           JOIN ehr_withdrawal_targets t ON t.scope=e.scope AND t.ref=e.ref
           JOIN ehr_receipts r ON r.issuer=t.issuer AND r.event=t.event AND r.content=t.digest
           WHERE e.scope=%s AND e.revision=%s AND t.issuer=%s AND NOT EXISTS (
               SELECT 1 FROM ehr_correction_requests c
               LEFT JOIN ehr_withdrawal_choices w ON w.submission=c.submission AND w.charge=c.charge
               WHERE c.submission=%s AND c.charge=%s AND (w.charge IS NULL OR c.login<>%s)
           ) LIMIT 1""",
        (peer.scope, case.chart_revision, fingerprint([peer.tenant, peer.chart]),
         fingerprint(case.claim_batch), fingerprint(case.name), fingerprint(frappe.session.user)),
    ))


def can_review(case):
    """Desk visibility hint only. Reauthorize and verify the frozen pair on POST."""
    try:
        cfg, uid, practice, office, reviewer = _route(case)
        resolve_staff_actor(frappe.session.user, practice_id=practice, office_id=office, capability="patient.read")
        actor = resolve_staff_actor(frappe.session.user, practice_id=practice, office_id=office, capability=REVIEW)
        if actor.roster_id != reviewer:
            return False
        batch = frappe.get_doc(BATCH, case.claim_batch)
        batch.check_permission("read")
        # Scope is version independent. This local visibility hint never locks or contacts the chart.
        peer = channel(cfg, uid, "2.0", dispatching=True)
        if _access(peer) != "active" and not _historical_hint(peer, case):
            return False
        return bool(batch.docstatus == 1 and batch.portal_reference and batch.file_sha256
                    and batch.file_sha256 == batch.upload_file_sha256 and batch.phi_snapshot_ref
                    and load_frozen_json(batch.frozen_billing).get("exchange_review_sha256"))
    except (frappe.PermissionError, RegistryAccessDenied, ValueError, KeyError, TypeError, AttributeError):
        return False


def _assignment(case, user):
    cfg, uid, practice, office, reviewer = _route(case)
    binding = _registry_link(case.subscriber_ref, (case.service_date,))
    if binding:
        current, patient, role, _ = binding
        if (current != practice or role.office != office
                or registry_binding_fingerprint(current, patient) != case.registry_binding_sha256):
            raise RegistryAccessDenied()
    elif case.get("registry_binding_sha256"):
        raise RegistryAccessDenied()
    resolve_staff_actor(user, practice_id=practice, office_id=office, capability="patient.read", for_update=True)
    actor = resolve_staff_actor(user, practice_id=practice, office_id=office, capability=REVIEW, for_update=True)
    if actor.roster_id != reviewer:
        raise RegistryAccessDenied()
    return cfg, uid, actor


def _access(peer):
    # The transport returns an ended state only with explicit historical entitlement.
    state = peer.authorize()
    if state not in ("active", "revoked", "superseded"):
        raise RegistryAccessDenied()
    return state


@contextmanager
def _reviewer(case, user):
    """Lock in the same order as release. Recheck authority before returning or committing."""
    cfg, uid, actor = _assignment(case, user)
    gate = locked(cfg)
    peer = channel(cfg, uid, gate.version())
    access = _access(peer)
    _require_evidence(peer, case.chart_encounter_ref, case.chart_revision)
    yield peer, actor, access
    frappe.only_for("OpenPractice Test Biller")
    frappe.only_for("OpenPractice Billing Evidence")
    case.check_permission("read")
    if require_staff_session() != user or _assignment(case, user) != (cfg, uid, actor):
        raise RegistryAccessDenied()
    if _access(peer) != access:
        raise RegistryAccessDenied()
    gate.current()


def review(case, work_id, action):
    from .open_practice.doctype.openpractice_claim_batch.openpractice_claim_batch import case_submission

    user = require_staff_session()
    if case.docstatus != 1 or not case.claim_batch:
        raise RegistryAccessDenied()
    with SiteLedger().transaction() as db:
        batch = frappe.get_doc(BATCH, case.claim_batch, for_update=True)
        batch.check_permission("read")
        _binding(case, batch, _cases(batch))
        with _reviewer(case, user) as (peer, actor, access):
            receipt = case_submission(case)
            work = correction_work(db, peer, case, receipt, user, actor, work_id=work_id, action=action,
                                   withdrawal_only=access != "active")
            batch.check_permission("read")
        if work is None:
            return {"status": "none"}
        if action is not None:
            return {"status": "recorded"}
        return {key: work[key] for key in ("id", "kind", "reason", "actions", "decision")}


@contextmanager
def assigned(receipt):
    """Return only recorded requests for this login, assignment and exact frozen batch."""
    user = require_staff_session()
    with SiteLedger().transaction() as db, ExitStack() as guards:
        batch = frappe.get_doc(BATCH, receipt.batch, for_update=True)
        batch.check_permission("read")
        rows = _cases(batch)
        selected = requested_cases(db, receipt, user)
        result = []
        for name in sorted(rows):
            if fingerprint(name) not in selected:
                continue
            case = frappe.get_doc(CASE, name)
            _binding(case, batch, rows)
            peer, actor, access = guards.enter_context(_reviewer(case, user))
            work = correction_work(db, peer, case, receipt, user, actor, withdrawal_only=access != "active")
            if not work or work["decision"] not in ("correct", "void"):
                raise RegistryAccessDenied()
            result.append(dict(case=name, action=work["decision"], reason=work["reason"],
                               requested_at=work["requested_at"]))
        if len(result) != len(selected):
            raise RegistryAccessDenied()
        yield result
