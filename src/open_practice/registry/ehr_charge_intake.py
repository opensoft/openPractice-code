"""PR-15. Queue pointer-only final receipts, then assess authenticated synthetic visits."""

from dataclasses import dataclass
import hmac
import json
from pathlib import Path
import time

import frappe

from open_practice import signed_visits
from open_practice.ehr_admission import binding, check, locked
from open_practice.ehr_history import fingerprint
from open_practice.ehr_transport import channel, config
from open_practice.ehr_wire import identity

from . import audit, charge_reconciliation, recovery
from .ehr_staff import _bound_patient, _clean
from .frappe_context import resolve_staff_actor
from .tokens import RegistryTokens
from .transport import opaque_id


OPTION = "registry_ehr_charge_review"


@dataclass(frozen=True)
class _Visit:
    uid: str
    encounter: str
    appointment: str
    day: str
    patient: str
    owner: audit.ChargeIntake

    def digest(self):
        return fingerprint([self.uid, self.encounter, self.appointment, self.day, self.patient,
                            self.owner.practice_id, self.owner.office_id, self.owner.roster_id])


def _visit(cfg, key):
    """Resolve one pinned encounter. Nothing in a notification can select the registry recipient."""
    check(frappe.conf.get(OPTION) == 1 and frappe.conf.get("registry_bench_acceptance") == 1)
    check(signed_visits.enabled(frappe.conf))
    check(frappe.conf.get("open_practice_practicelab") == 1
          and frappe.conf.get("open_practice_novitas_roster_mode") == "approved-synthetic")
    candidates = [row for row in signed_visits._local_index(cfg).values() if row and fingerprint(row[1]) == key]
    check(len(candidates) == 1)
    uid, encounter, item = candidates[0]
    link = cfg["links"][uid]
    owner = audit.ChargeIntake(**link["claim_review"])
    registry = frappe.conf["open_practice_novitas_registry"]
    patient = opaque_id(registry["subscribers"][link["subscriber"]])
    check(opaque_id(owner.practice_id) == registry["practice_id"] and opaque_id(owner.office_id)
          and opaque_id(owner.roster_id))
    expected = (owner.practice_id, owner.office_id, patient)
    appointment = opaque_id(item["appointment_id"])
    check(item == signed_visits._visit(appointment, item["service_date"], expected))
    return _Visit(uid, encounter, appointment, item["service_date"], patient, owner)


def _proof(fields):
    return audit._digest(audit._master_key(), "ehr-final-review", list(fields))


def stage(peer, message):
    """First delivery only. The receiver holds its peer lock and owns this commit."""
    if not frappe.conf.get(OPTION):
        return
    refs = message["payload"]["resource_refs"]
    encounters = [ref["id"] for ref in refs if ref["resource_type"] == "Encounter"]
    check(len(encounters) == 1)
    key = fingerprint(encounters[0])
    visit = _visit(config("practice"), key)
    check(visit.uid == peer.link)
    targets = json.dumps(sorted(fingerprint(identity(ref)) for ref in refs))
    fields = (fingerprint([peer.tenant, peer.chart]), message["message_id"], peer.scope,
              binding(peer, message), key, targets, visit.digest(), "")
    frappe.db.sql(
        """INSERT INTO ehr_final_reviews (issuer,event,scope,content,encounter,targets,route_key,assessed,proof,due)
           VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""", (*fields, _proof(fields), int(time.time())),
    )


def require_clear(peer, encounter):
    """Run under the same peer lock before a linked visit can enter billing."""
    check(not frappe.db.sql(
        "SELECT 1 FROM ehr_final_reviews WHERE scope=%s AND encounter=%s LIMIT 1 FOR UPDATE",
        (peer.scope, fingerprint(encounter)),
    ))


def _authorize(visit, cfg):
    from open_practice.desk_billing import registry_mock_subscribers, unique_subscribers
    from .ehr_correction_site import _lock_recipients

    owner = visit.owner
    user = _lock_recipients(owner, [owner.roster_id]).get(owner.roster_id)
    check(user and user in cfg["operators"] and cfg["operator_role"] in frappe.get_roles(user))
    subscribers = registry_mock_subscribers(owner.practice_id, user)
    check(unique_subscribers(subscribers).get(visit.patient) == cfg["links"][visit.uid]["subscriber"])
    from . import lifecycle
    from .sessions import _visit as appointment

    saved = appointment(owner.practice_id, owner.office_id, visit.appointment)
    check(saved.registry_patient == visit.patient and str(saved.day) == visit.day)
    patient = _bound_patient(owner, visit.patient)
    check(patient["active"] and lifecycle.allows_activity(owner.practice_id, visit.patient, visit.day,
                                                          office=owner.office_id))
    affected = charge_reconciliation.charge_parties(owner.practice_id, patient["party_id"])
    for permission, office in (("patient.read", owner.office_id), ("billing.claim.review", owner.office_id),
                               ("patient.identity.link", None)):
        staff = resolve_staff_actor(user, practice_id=owner.practice_id, office_id=office,
                                    capability=permission, for_update=True)
        check(staff.roster_id == owner.roster_id and staff.party_id not in affected)


def _current_targets(scope, visit, revision, targets):
    """A notice may name a subset. Follow only evidenced predecessors for this encounter."""
    rows = frappe.db.sql(
        """SELECT h.ref,h.previous,e.ref FROM ehr_fact_history h
           LEFT JOIN ehr_evidence e ON e.scope=h.scope AND e.ref=h.ref AND e.revision=%s
           WHERE h.scope=%s AND h.encounter=%s FOR UPDATE""",
        (revision, scope, fingerprint(visit.encounter)),
    )
    previous = {ref: prior for ref, prior, _ in rows}
    active = {ref for ref, _, current in rows if current}
    covered = set()
    for ref in active:
        while ref and ref not in covered:
            covered.add(ref)
            ref = previous.get(ref)
    required = set(json.loads(targets))
    check(required and active)
    if not required <= covered:
        # Signed Encounter rows cannot carry a predecessor. A correction that arrived
        # first needs this snapshot to be durable before its replay can prove the edge.
        waiting = frappe.db.sql(
            """SELECT p.ref FROM ehr_pending_edges p JOIN ehr_evidence e ON e.scope=p.scope AND e.ref=p.ref
               WHERE p.scope=%s AND e.revision=%s LIMIT 1 FOR UPDATE""", (scope, revision),
        )
        check(waiting)
        return None
    return not required <= active


def _assess(visit, cfg, gate, peer, event, targets, resume):
    from open_practice.ehr_site import _queued_projection

    facts = _queued_projection(visit.encounter, cfg, visit.uid, gate, peer, resume)
    check(facts and facts.subscriber_ref == peer.subscriber and str(facts.service_date) == visit.day)
    refreshed = _current_targets(peer.scope, visit, facts.revision, targets)
    current = config("practice")
    check(_visit(current, fingerprint(visit.encounter)) == visit)
    renewed = channel(current, visit.uid, gate.version())
    check(renewed.scope == peer.scope and renewed.key == peer.key)
    renewed.require("read")
    _authorize(visit, current)
    gate.current()
    if refreshed is None:
        # Only authenticated history is durable. The review is still outstanding.
        _serving()
        frappe.db.commit()
        raise ValueError("Pending clinical correction.")
    fact = dict(patient_id=visit.patient, service_on=visit.day, encounter_ref=visit.encounter,
                fact_ref=facts.revision, event="new")
    result = charge_reconciliation.assess_fact(
        visit.owner, fact, tokens=RegistryTokens(audit._master_key()), request_id=event,
    )
    check(result["status"] in ("held", "normal_finalization"))
    return audit.record_event(
        visit.owner, action="assess_signed_visit", request_id=event,
        subjects=[visit.owner.roster_id, *result["work_ids"]], reason_code=result["status"],
        after={"revision": facts.revision, "superseded": refreshed},
    )


class _AlreadyClaimed(Exception):
    """The reply lost a race to another worker and must be discarded."""


@dataclass(frozen=True, repr=False)
class _Notice:
    visit: _Visit
    cfg: dict
    gate: object
    peer: object
    fields: tuple
    targets: str
    proof: str
    assessed: str


def _lock_notice(issuer, event, key, now):
    cfg = config("practice")
    visit = _visit(cfg, key)
    practice = visit.owner.practice_id
    audit._lock_practice(practice)
    _authorize(visit, cfg)
    gate = locked(cfg)
    peer = channel(cfg, visit.uid, gate.version())
    rows = frappe.db.sql(
        """SELECT q.scope,q.content,q.encounter,q.targets,q.route_key,q.assessed,q.proof,r.content
           FROM ehr_final_reviews q LEFT JOIN ehr_receipts r ON r.issuer=q.issuer AND r.event=q.event
           WHERE q.issuer=%s AND q.event=%s AND q.due<=%s FOR UPDATE""", (issuer, event, now),
    )
    if not rows:
        frappe.db.rollback()
        return None
    scope, content, stored, targets, route, assessed, proof, accepted = rows[0]
    fields = (issuer, event, scope, content, stored, targets, route)
    check(hmac.compare_digest(proof, _proof((*fields, assessed))))
    check(scope == peer.scope and content == accepted and stored == key and route == visit.digest())
    return _Notice(visit, cfg, gate, peer, fields, targets, proof, assessed)


def _serving():
    """A scheduled job can outlive its cached site configuration."""
    recovery.require_serving()
    live = json.loads(Path(frappe.get_site_path("site_config.json")).read_bytes())
    for key in ("registry_recovery_quarantine", OPTION, "ehr_exchange", "open_practice_novitas_registry",
                "registry_bench_acceptance", "open_practice_practicelab", "open_practice_novitas_test",
                "open_practice_novitas_roster_mode", "open_practice_manual_charge_entry"):
        if live.get(key) != frappe.conf.get(key):
            raise recovery.RecoveryUnavailable("The scheduled review configuration changed.")


def _process(issuer, event, key, now):
    initial = _lock_notice(issuer, event, key, now)
    if initial is None:
        return 0
    visit = initial.visit
    practice = visit.owner.practice_id
    proof = initial.proof
    if not initial.assessed:
        def resume():
            # Reacquire in registry order before opening the response. A second
            # worker can already have completed the job or moved its retry time.
            _serving()
            locked_notice = _lock_notice(issuer, event, key, now)
            if locked_notice is None or locked_notice.assessed:
                raise _AlreadyClaimed
            check(locked_notice.visit == visit and hmac.compare_digest(proof, locked_notice.proof))
            _serving()
            return locked_notice.gate, locked_notice.peer

        try:
            assessed = _assess(visit, initial.cfg, initial.gate, initial.peer, event, initial.targets, resume)
        except _AlreadyClaimed:
            frappe.db.rollback()
            return 0
        proof = _proof((*initial.fields, assessed))
        frappe.db.sql("UPDATE ehr_final_reviews SET assessed=%s,proof=%s WHERE issuer=%s AND event=%s",
                      (assessed, proof, issuer, event))
    # The row continues to block preparation through a failed post-commit checkpoint.
    # On retry publish the committed tail without reading the chart or creating work again.
    _serving()
    audit.commit_and_anchor(practice)
    _serving()
    frappe.db.sql("DELETE FROM ehr_final_reviews WHERE issuer=%s AND event=%s AND proof=%s",
                  (issuer, event, proof))
    removed = frappe.db._cursor.rowcount
    frappe.db.commit()
    return removed


def _drain():
    now = int(time.time())
    due = frappe.db.sql(
        "SELECT issuer,event,encounter FROM ehr_final_reviews WHERE due<=%s ORDER BY due,issuer,event LIMIT 8",
        (now,),
    )
    frappe.db.rollback()
    completed = 0
    failed = False
    for issuer, event, key in due:
        _serving()
        try:
            completed += _process(issuer, event, key, now)
            continue
        except recovery.RecoveryUnavailable:
            frappe.db.rollback()
            raise
        except Exception:
            pass
        frappe.db.rollback()
        _serving()
        frappe.db.sql("UPDATE ehr_final_reviews SET due=%s WHERE issuer=%s AND event=%s AND due<=%s",
                      (int(time.time()) + 60, issuer, event, now))
        failed |= frappe.db._cursor.rowcount == 1
        frappe.db.commit()
    return None if failed else completed


def _single_worker():
    # A connection-scoped advisory lock survives SQL rollback but dies with this
    # connection. Only scheduled drains contend. Web requests never take this lock.
    name = fingerprint(["signed-visit-drain", frappe.local.site])
    acquired = frappe.db.sql("SELECT GET_LOCK(%s,0)", (name,))[0][0]
    check(acquired in (0, 1))
    if not acquired:
        return 0
    try:
        return _drain()
    finally:
        frappe.db.sql("SELECT RELEASE_LOCK(%s)", (name,))


def _isolated():
    caller = frappe.local.db
    try:
        frappe.connect(set_admin_as_user=False)
        check(frappe.local.db is not caller)
        return _single_worker()
    finally:
        owned = frappe.local.db
        frappe.local.db = caller
        if owned is not caller:
            owned.close()


def assess_due():
    """One transaction per notification. Keep transport and bookkeeping errors out of scheduler traces."""
    if not frappe.conf.get(OPTION):
        return 0
    recovery.require_serving()
    _clean(frappe.db)
    try:
        count = _isolated()
    except Exception:
        count = None
    if count is None:
        raise RuntimeError("Signed visit reconciliation needs attention.")
    return count
