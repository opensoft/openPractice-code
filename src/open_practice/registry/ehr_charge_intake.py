"""PR-15. Queue pointer-only final receipts, then assess authenticated synthetic visits."""

from dataclasses import dataclass
import hmac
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
    targets = fingerprint(sorted(fingerprint(identity(ref)) for ref in refs))
    fields = (fingerprint([peer.tenant, peer.chart]), message["message_id"], peer.scope,
              binding(peer, message), key, targets, visit.digest())
    frappe.db.sql(
        """INSERT INTO ehr_final_reviews (issuer,event,scope,content,encounter,targets,route_key,proof)
           VALUES (%s,%s,%s,%s,%s,%s,%s,%s)""", (*fields, _proof(fields)),
    )


def require_clear(peer, encounter):
    """Run under the same peer lock before a linked visit can enter billing."""
    if frappe.conf.get("registry_bench_acceptance") == 1 or frappe.conf.get(OPTION):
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
    patient = _bound_patient(owner, visit.patient)
    check(patient["active"])
    affected = charge_reconciliation.charge_parties(owner.practice_id, patient["party_id"])
    for permission, office in (("patient.read", owner.office_id), ("billing.claim.review", owner.office_id),
                               ("patient.identity.link", None)):
        staff = resolve_staff_actor(user, practice_id=owner.practice_id, office_id=office,
                                    capability=permission, for_update=True)
        check(staff.roster_id == owner.roster_id and staff.party_id not in affected)


def _assess(visit, cfg, gate, peer, event, targets):
    from open_practice.ehr_site import _read_projection

    peer.require("read")
    facts = _read_projection(visit.encounter, cfg, visit.uid, gate, peer)
    check(facts and facts.subscriber_ref == peer.subscriber and str(facts.service_date) == visit.day)
    rows = frappe.db.sql("SELECT ref FROM ehr_evidence WHERE scope=%s AND revision=%s FOR UPDATE",
                         (peer.scope, facts.revision))
    check(fingerprint(sorted(row[0] for row in rows)) == targets)
    current = config("practice")
    check(_visit(current, fingerprint(visit.encounter)) == visit)
    renewed = channel(current, visit.uid, gate.version())
    check(renewed.scope == peer.scope and renewed.key == peer.key)
    renewed.require("read")
    _authorize(visit, current)
    gate.current()
    fact = dict(patient_id=visit.patient, service_on=visit.day, encounter_ref=visit.encounter,
                fact_ref=facts.revision, event="new")
    result = charge_reconciliation.assess_fact(
        visit.owner, fact, tokens=RegistryTokens(audit._master_key()), request_id=event,
    )
    check(result["status"] in ("held", "normal_finalization"))
    audit.record_event(visit.owner, action="assess_signed_visit", request_id=event,
                       subjects=[visit.owner.roster_id, *result["work_ids"]], reason_code=result["status"])


def _process(issuer, event, key, now):
    cfg = config("practice")
    visit = _visit(cfg, key)
    practice = visit.owner.practice_id
    audit._lock_practice(practice)
    _authorize(visit, cfg)
    gate = locked(cfg)
    peer = channel(cfg, visit.uid, gate.version())
    rows = frappe.db.sql(
        """SELECT q.scope,q.content,q.encounter,q.targets,q.route_key,q.proof,r.content
           FROM ehr_final_reviews q LEFT JOIN ehr_receipts r ON r.issuer=q.issuer AND r.event=q.event
           WHERE q.issuer=%s AND q.event=%s AND q.due<=%s FOR UPDATE""", (issuer, event, now),
    )
    if not rows:
        frappe.db.rollback()
        return 0
    scope, content, stored, targets, route, proof, accepted = rows[0]
    check(hmac.compare_digest(proof, _proof((issuer, event, scope, content, stored, targets, route))))
    check(scope == peer.scope and content == accepted and stored == key and route == visit.digest())
    _assess(visit, cfg, gate, peer, event, targets)
    frappe.db.sql("DELETE FROM ehr_final_reviews WHERE issuer=%s AND event=%s", (issuer, event))
    audit.commit_and_anchor(practice)
    return 1


def assess_due():
    """One transaction per notification. Do not log exceptions from the clinical transport."""
    if not frappe.conf.get(OPTION):
        return 0
    recovery.require_serving()
    _clean(frappe.db)
    now = int(time.time())
    due = frappe.db.sql(
        "SELECT issuer,event,encounter FROM ehr_final_reviews WHERE due<=%s ORDER BY due,issuer,event LIMIT 8",
        (now,),
    )
    frappe.db.rollback()
    completed = 0
    failed = False
    for issuer, event, key in due:
        try:
            completed += _process(issuer, event, key, now)
        except Exception:
            frappe.db.rollback()
            failed = True
            frappe.db.sql("UPDATE ehr_final_reviews SET due=%s WHERE issuer=%s AND event=%s AND due<=%s",
                          (int(time.time()) + 60, issuer, event, now))
            frappe.db.commit()
    if failed:
        raise RuntimeError("Signed visit reconciliation needs attention.")
    return completed
