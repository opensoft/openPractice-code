"""Run before provisioning on fresh sites as in deploy/practicelab/clinical-facts.md.

From this checkout in the disposable bench, with QA_EHR_DISPOSABLE=1, run
PYTHONPATH=deploy/practicelab <bench-python> tests/registry/site_ehr_link.py
instead of the ordinary clinical exchange test. Both sites must be unbound.

This exercises the installed practice app with real independent MariaDB
connections. The staff cases persist synthetic registry records and simulate
browser request metadata. The responding peer is an in-process double. No patient link is added to clinical admission or billing.
"""

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import replace
import json
import os
from pathlib import Path
from secrets import token_bytes
from tempfile import TemporaryDirectory
from threading import Barrier
from unittest import TestCase
from unittest.mock import patch
from uuid import uuid4

import frappe

from open_practice.ehr_contract import EhrRefusal
from open_practice.ehr_store import install_tables
from open_practice.registry.ehr_link import DIGEST
from open_practice.registry.ehr_link_store import SiteLinkJournal
from open_practice.registry.transport import ApiFault
from ehr_link_fixture import LinkTrial


def exercise(disposable_site, schema, report):
    if not __debug__ or os.environ.get("QA_EHR_DISPOSABLE") != "1":
        raise RuntimeError("Disposable EHR fixture required.")
    # The link-only fixture does not provision network transport. Supply a
    # server-owned synthetic route for the practice in this process only.
    fixture = dict(role="practice", local_site="practice-qa.localhost", peer_site="chart-qa.localhost",
                   practice="SYN-PRACTICE", chart="SYN-CHART", tenant="SYN-TEST",
                   integration_user="synthetic-integration", operators={},
                   transport_key=token_bytes(32).hex(), link_key=token_bytes(32).hex(), patient_link_pin=DIGEST)

    @contextmanager
    def site(role):
        with disposable_site(role):
            if role != "practice" or frappe.local.site != fixture["local_site"] or frappe.conf.get("ehr_exchange"):
                raise RuntimeError("Wrong fixture.")
            with patch.dict(frappe.conf, ehr_exchange=dict(fixture)):
                yield

    check = TestCase()
    with TemporaryDirectory() as folder:
        trial = LinkTrial(Path(folder), schema)
        trial.close()
        key = token_bytes(32)
        with site("practice"):
            cfg = frappe.conf.ehr_exchange
            trial.chart.route = replace(trial.chart.route, practice_issuer=cfg["practice"], ehr_issuer=cfg["chart"])
            trial.chart.patients["OC-1"]["issuer"] = cfg["chart"]
            route = trial.chart.route
            install_tables()
            assert not frappe.db.sql("SELECT 1 FROM ehr_patient_link")
            trial.links = SiteLinkJournal(route, key=key)
            selection = dict(patient_id="patient-1", mode="link_existing", ehr_patient_id="OC-1")
            view = trial.service().preview(selection)
            with check.assertRaises(ApiFault):
                trial.service().confirm(dict(comparison=view["comparison"], confirmed=False))
            assert not frappe.db.sql("SELECT 1 FROM ehr_patient_link")
            nonce = uuid4().hex
            frappe.db.sql("INSERT INTO ehr_pending(nonce) VALUES(%s)", (nonce,))
            exchange = trial.chart.exchange

            def lost(message, **options):
                # Observe the already committed approval on another connection.
                row = SiteLinkJournal(route, key=key).entry(message["link_id"])
                assert row["state"] == "pending" and row["actor"] == trial.grant.roster_id
                exchange(message, **options)
                raise TimeoutError()

            with patch.object(trial.chart, "exchange", lost), check.assertRaises(TimeoutError):
                trial.service().confirm(dict(comparison=view["comparison"], confirmed=True))
            frappe.db.rollback()

    request, = trial.chart.requests
    uid = request["link_id"]
    with site("practice"):
        assert not frappe.db.sql("SELECT 1 FROM ehr_pending WHERE nonce=%s", (nonce,))
        install_tables()
        trial.links = SiteLinkJournal(route, key=key)
        assert trial.links.entry(uid)["state"] == "pending"
        assert trial.links.receipt(uid) is None
        with check.assertRaises(EhrRefusal):
            SiteLinkJournal(route, key=token_bytes(32)).latest_attempt(route, "patient-1")
        with patch("cryptography.fernet.time.time", return_value=4000000000):
            with check.assertRaisesRegex(ApiFault, "refresh_search"):
                trial.service().confirm(dict(comparison=view["comparison"], confirmed=True))
            renewed = trial.service().preview(selection)
            confirmation = dict(comparison=renewed["comparison"], confirmed=True)
            receipt = trial.service().confirm(confirmation)
            assert receipt == dict(link_id=uid, status="active")
            assert trial.service().confirm(confirmation) == receipt
    with site("practice"):
        trial.links = SiteLinkJournal(route, key=key)
        row = trial.links.entry(uid)
        assert row["target"] == request["subject"]["ehr_patient"]
        assert row["message_id"] == request["message_id"] and row["actor"] == trial.grant.roster_id
        assert row["result_id"] == trial.chart.replies[row["message_id"]][1]["message_id"]
        assert trial.links.receipt(uid) == receipt and len(trial.chart.requests) == 1
        assert "snapshot" not in row and "birth_date" not in str(row)
        saved, = frappe.db.sql("SELECT * FROM ehr_patient_link")
        assert all(field not in str(saved) for field in ("OC-1", "patient-1", "registrar-1", "Synthetic-Ana"))
        with check.assertRaises(EhrRefusal):
            SiteLinkJournal(replace(route, office_id="other"), key=key).receipt(uid)
        report("site-journal", before_delivery=True, caller_rolled_back=True, migration_replayed=True,
               expired_ticket_blocked=True, approvals=1, peer_commits=1, receipt_reopened=True,
               sealed=True, wrong_key_held=True, wrong_office_held=True)

    _race(site, trial, key, report)
    _registry(site, trial, key, report)


def _race(site, trial, key, report):
    trial.patients["other"] = dict(trial.patients["patient-1"], patient_id="other")
    select = dict(mode="create_new", patient_id="other")
    with site("practice"):
        trial.links = SiteLinkJournal(trial.chart.route, key=key)
        tickets = [trial.service().preview(select)["comparison"] for _ in range(2)]
    start = Barrier(2)

    def submit(ticket):
        with site("practice"):
            service = trial.service()
            service.journal = SiteLinkJournal(service.route, key=key)
            start.wait(timeout=30)
            try:
                return service.confirm(dict(comparison=ticket, confirmed=True))
            except ApiFault as error:
                return error.code

    with ThreadPoolExecutor(max_workers=2) as pool:
        responses = list(pool.map(submit, tickets))
        assert responses.count("refresh_search") == 1 and {"active"} == {
            reply["status"] for reply in responses if isinstance(reply, dict)
        }
    with site("practice"):
        assert len(trial.chart.requests) == 2
        assert frappe.db.sql("SELECT COUNT(*) FROM ehr_patient_link WHERE state='active'")[0][0] == 2
        assert not frappe.db.count("OpenPractice Billing Case") and not frappe.db.count("OpenPractice Claim Batch")
        report("site-journal-race", independent_workers=2, new_approvals=1, new_peer_commits=1,
               stale_confirmations=1, billing_cases=0, claim_batches=0)

    for index in range(5):
        _same_request(site, trial, submit, index)
    report("site-journal-replay", independent_workers=2, identical_receipts=True, rounds=5, new_peer_commits=5)


def _same_request(site, trial, submit, index):
    patient = f"same-{index}"
    trial.patients[patient] = dict(trial.patients["patient-1"], patient_id=patient)
    with site("practice"):
        ticket = trial.service().preview(dict(mode="create_new", patient_id=patient))["comparison"]
    both_delivered = Barrier(2)
    exchange = trial.chart.exchange

    def together(*args, **kwargs):
        result = exchange(*args, **kwargs)
        both_delivered.wait(timeout=30)
        return result

    with patch.object(trial.chart, "exchange", together), ThreadPoolExecutor(max_workers=2) as pool:
        first, second = pool.map(submit, [ticket, ticket])
    assert first == second and first["status"] == "active" and len(trial.chart.requests) == 3 + index
    with site("practice"):
        assert frappe.db.sql("SELECT COUNT(*) FROM ehr_patient_link")[0][0] == 3 + index
        assert trial.links.receipt(first["link_id"]) == first


_USER = "synthetic-chart-staff@example.com"


def _seed_staff(route):
    from ehr_link_fixture import synthetic_legal_name
    from open_practice.registry import audit, patients

    def insert(doctype, **fields):
        return frappe.get_doc(dict(doctype=doctype, **fields)).insert(ignore_permissions=True)

    practice, office = route.practice_id, route.office_id
    insert("User", email=_USER, first_name="Synthetic", enabled=1, send_welcome_email=0)
    for doctype, name, fields in (
        ("Registry Practice", practice, dict(time_zone="America/Denver")),
        ("Registry Office", office, dict(practice=practice)),
        ("Registry Office", "elsewhere", dict(practice=practice)),
    ):
        frappe.get_doc(dict(doctype=doctype, active=1, **fields)).insert(ignore_permissions=True, set_name=name)

    def registration(name):
        return patients.parse_registration(dict(legal_name=name, birth_date="1990-04-07", administrative_sex="female"))

    staff = patients.create_person(practice, registration(dict(given=["Synthetic"], family="Registrar")))
    binding = insert("Registry Roster Binding", practice=practice, user=_USER, party_id=staff.name,
                     actor_kind="human", active=1)
    grants = [
        insert("Registry Staff Grant", roster_binding=binding.name, role="registrar", office=office,
               capability=capability, active=1).name for capability in ("patient.read", "patient.ehr.link")
    ]
    ids = [patients.create_patient(practice, location, registration(synthetic_legal_name()))["patient_id"]
           for location in (office, "elsewhere", office, office, office)]
    audit.initialize_practice_anchor(practice)
    frappe.db.commit()
    return binding.name, grants, ids


def _request():
    from werkzeug.wrappers import Request

    sid, csrf = uuid4().hex, uuid4().hex
    frappe.set_user(_USER)
    frappe.local.session = frappe._dict(user=_USER, sid=sid, data=frappe._dict(csrf_token=csrf))
    frappe.local.request = Request.from_values(method="POST", headers={"Cookie": f"sid={sid}", "X-Frappe-CSRF-Token": csrf})


def _edit(route, patient_id, preferred):
    from open_practice.registry import patients

    patient = patients.get_patient(route.practice_id, patient_id)
    patients.update_patient(patient, {"preferred_name": preferred}, expected_revision=patient["revision"])
    frappe.db.commit()


def _authorize_cases(options, grants, selection, other):
    from open_practice.registry import ehr_staff, recovery

    check = TestCase()
    with patch.object(options["peer"], "access", side_effect=AssertionError):
        with check.assertRaises(frappe.PermissionError):
            ehr_staff.preview(selection, **options)
        _request()
        with patch.dict(frappe.conf, registry_recovery_quarantine=1), check.assertRaises(recovery.RecoveryUnavailable):
            ehr_staff.preview(selection, **options)
        for grant in grants:
            frappe.db.set_value("Registry Staff Grant", grant, "active", 0)
            frappe.db.commit()
            with check.assertRaises(frappe.PermissionError):
                ehr_staff.preview(selection, **options)
            frappe.db.set_value("Registry Staff Grant", grant, "active", 1)
            frappe.db.commit()
        with check.assertRaises(frappe.PermissionError):
            ehr_staff.preview(dict(selection, patient_id=other), **options)
        nonce = uuid4().hex
        frappe.db.sql("INSERT INTO ehr_pending(nonce) VALUES(%s)", (nonce,))
        with check.assertRaises(EhrRefusal):
            ehr_staff.preview(selection, **options)
        assert frappe.db.sql("SELECT 1 FROM ehr_pending WHERE nonce=%s", (nonce,))
        frappe.db.rollback()
        assert not frappe.db.sql("SELECT 1 FROM ehr_pending WHERE nonce=%s", (nonce,))


def _activity(route, patient_id, *, seed=False):
    from datetime import timedelta
    from open_practice.registry import dependencies, hard_delete, hard_delete_policy, patients, reviews

    practice = route.practice_id
    person = patients.get_patient(practice, patient_id)
    with patch.dict(frappe.conf, registry_bench_acceptance=1):
        if seed:
            frappe.get_doc(dict(
                doctype=dependencies.EVIDENCE, practice=practice, patient=patient_id,
                source_ref=uuid4().hex, valid_until=reviews.work_now() + timedelta(days=1),
                ehr_state="none", activity_complete=1,
                lifetime_activity_json=json.dumps(dict.fromkeys(hard_delete_policy.LIFETIME_SOURCES, "absent")),
            )).insert(ignore_permissions=True)
            assert hard_delete._assess(person).blocker is None
            assert dependencies.retirement_decision_evidence(practice, patient_id, reviews.work_now())
            frappe.db.commit()
        else:
            for enabled in (frappe.conf.ehr_exchange, None):
                with patch.dict(frappe.conf, ehr_exchange=enabled):
                    assert hard_delete._assess(person).blocker == "linked_activity"
                    assert dependencies.retirement_decision_evidence(practice, patient_id, reviews.work_now()) is None
                    assert dependencies.retirement_evidence(practice, patient_id, reviews.work_now()) is not None
            frappe.db.rollback()


def _effective_and_audit(options, selection):
    from open_practice.registry import audit, ehr_staff

    peer = options["peer"]
    practice = options["route"].practice_id
    patient = selection["patient_id"]

    def lifecycle(active, cutoff=None, restored=None):
        frappe.db.set_value("Registry Patient Role", patient, dict(
            active=active, deactivated_on=cutoff, reactivated_on=restored,
        ))
        frappe.db.commit()

    lifecycle(1, "2000-01-01", "2999-01-01")
    with patch.object(peer, "access", side_effect=AssertionError), TestCase().assertRaises(frappe.PermissionError):
        ehr_staff.preview(selection, **options)
    lifecycle(0, "2999-01-01")
    with patch.object(peer, "exchange", side_effect=AssertionError):
        for target in ("OC-STAFF", "OC-1"):
            ehr_staff.preview(dict(selection, ehr_patient_id=target), **options)
    assert audit.verify_practice(practice) == 2
    rows = frappe.db.get_values("Registry Audit Event", {"practice": practice}, ["metadata"])
    assert len(rows) == 2 and all(value not in str(rows) for value in ("OC-STAFF", "OC-1", "Synthetic", "1990-04-07"))
    targets = {json.loads(row[0])["subjects"][1] for row in rows}
    assert len(targets) == 2 and all(len(target) == 64 for target in targets)
    lifecycle(1)


def _other_connection(site, change):
    def run():
        with site("practice"):
            frappe.db.sql("SET SESSION innodb_lock_wait_timeout=3")
            change()
            frappe.db.commit()

    with ThreadPoolExecutor(max_workers=1) as pool:
        pool.submit(run).result(timeout=30)


def _revoke_during_comparison(site, options, selection, grant):
    from open_practice.registry import ehr_staff

    peer = options["peer"]
    access = peer.access
    calls = []

    def revoke(patient_id):
        calls.append(patient_id)
        if len(calls) == 2:
            _other_connection(site, lambda: frappe.db.set_value("Registry Staff Grant", grant, "active", 0))
        return access(patient_id)

    consent = dict(comparison=ehr_staff.preview(selection, **options)["comparison"], confirmed=True)
    with patch.object(peer, "access", revoke), patch.object(peer, "exchange", side_effect=AssertionError):
        with TestCase().assertRaises(frappe.PermissionError):
            ehr_staff.confirm(consent, **options)
    assert len(calls) == 2
    assert not frappe.db.sql("SELECT 1 FROM ehr_registry_link_index")
    frappe.db.set_value("Registry Staff Grant", grant, "active", 1)
    frappe.db.commit()


def _preserve_savepoint(options, selection):
    from open_practice.registry import ehr_staff

    caller = frappe.local.db
    nonce = uuid4().hex
    caller.sql("INSERT INTO ehr_pending(nonce) VALUES(%s)", (nonce,))
    caller.savepoint("keep_prior_write")
    caller.rollback(save_point="keep_prior_write")
    if caller.transaction_writes:
        with TestCase().assertRaises(EhrRefusal):
            ehr_staff.preview(selection, **options)
    else:
        assert ehr_staff.preview(selection, **options)["comparison"]
    assert frappe.local.db is caller
    assert caller.sql("SELECT 1 FROM ehr_pending WHERE nonce=%s", (nonce,))
    caller.rollback()
    assert not caller.sql("SELECT 1 FROM ehr_pending WHERE nonce=%s", (nonce,))


def _staff_run(options, staff, selection):
    from open_practice.registry import ehr_staff

    check = TestCase()
    route, peer = options["route"], options["peer"]
    before = len(peer.requests)
    view = ehr_staff.preview(selection, **options)
    assert view["practice"] == view["ehr"]
    consent = dict(comparison=view["comparison"], confirmed=True)
    with check.assertRaises(ApiFault):
        ehr_staff.confirm(dict(consent, confirmed=False), **options)
    _edit(route, selection["patient_id"], "Synthetic-Preferred")
    with check.assertRaisesRegex(ApiFault, "refresh_search"):
        ehr_staff.confirm(consent, **options)
    assert len(peer.requests) == before
    new = ehr_staff.preview(selection, **options)
    consent = dict(comparison=new["comparison"], confirmed=True)
    receipt = ehr_staff.confirm(consent, **options)
    assert receipt["status"] == "active" and len(peer.requests) == before + 1
    sent = peer.requests[-1]
    payload = sent["payload"]
    assert sent["subject"]["openpractice_patient"]["value"] == selection["patient_id"]
    assert payload["confirmed_by"] == staff and payload["demographic_version"] == 2
    assert payload["snapshot"]["preferred_name"] == "Synthetic-Preferred"
    assert {"telecom", "address", "confidential_communication"} <= payload["snapshot"].keys()
    assert not {"guarantor", "coverages", "party_id", "revision"} & payload["snapshot"].keys()
    return consent, receipt


def _changed_during_exchange(site, options, patient_id):
    from open_practice.registry import ehr_staff

    route, peer = options["route"], options["peer"]
    select = dict(mode="create_new", patient_id=patient_id)
    consent = dict(comparison=ehr_staff.preview(select, **options)["comparison"], confirmed=True)
    exchange = peer.exchange
    before = len(peer.requests)

    def changed(message, **kwargs):
        reply = exchange(message, **kwargs)
        _other_connection(site, lambda: _edit(route, patient_id, "Synthetic-Changed"))
        return reply

    check = TestCase()
    with patch.object(peer, "exchange", changed), check.assertRaisesRegex(ApiFault, "refresh_search"):
        ehr_staff.confirm(consent, **options)
    journal = SiteLinkJournal(route, key=options["key"])
    approval = journal.latest_attempt(route, patient_id)
    assert approval["pending"] and journal.receipt(approval["link_id"]) is None
    with check.assertRaises(EhrRefusal):
        ehr_staff.preview(select, **options)
    assert len(peer.requests) == before + 1 and journal.latest_attempt(route, patient_id) == approval


def _changed_chart(options, patient):
    from open_practice.registry import ehr_staff

    peer = options["peer"]
    peer.patients["OC-EDIT"] = dict(peer.patients["OC-1"], id="OC-EDIT")
    selection = dict(patient_id=patient, mode="link_existing", ehr_patient_id="OC-EDIT")
    consent = dict(comparison=ehr_staff.preview(selection, **options)["comparison"], confirmed=True)
    exchange = peer.exchange

    def lost(message, **kwargs):
        exchange(message, **kwargs)
        peer.patients["OC-EDIT"]["revision"] = "rev-2"
        raise TimeoutError()

    with patch.object(peer, "exchange", lost), TestCase().assertRaises(TimeoutError):
        ehr_staff.confirm(consent, **options)


def _recover_after_change(site, options, config, staff, grant, changed, chart_changed, report):
    from open_practice.registry import audit, ehr_staff

    peer, route = options["peer"], options["route"]
    before = len(peer.requests)
    messages = peer.requests[-2:]
    assert [message["payload"]["mode"] for message in messages] == ["create_new", "link_existing"]
    lookup = peer.read_result

    def revoked(*args):
        _other_connection(site, lambda: frappe.db.set_value("Registry Staff Grant", grant, "active", 0))
        return lookup(*args)

    with site("practice"), patch.dict(frappe.conf, **config), patch.object(peer, "exchange", side_effect=AssertionError):
        _request()
        journal = SiteLinkJournal(route, key=options["key"])
        with patch.object(peer, "read_result", revoked), TestCase().assertRaises(frappe.PermissionError):
            ehr_staff.reconcile(dict(patient_id=changed), **options)
        assert journal.latest_attempt(route, changed)["pending"] and journal.receipt(messages[0]["link_id"]) is None
        frappe.db.set_value("Registry Staff Grant", grant, "active", 1)
        frappe.db.commit()

        for patient, sent in zip((changed, chart_changed), messages, strict=True):
            with patch.object(peer, "read_result", wraps=lookup) as replay:
                held = ehr_staff.reconcile(dict(patient_id=patient), **options)
                replay.assert_called_once_with(patient, sent["link_id"], sent["message_id"])
            assert held == dict(link_id=sent["link_id"], status="comparison_required")
            row = journal.entry(sent["link_id"])
            original = peer.replies[sent["message_id"]][1]
            assert row["actor"] == staff and row["version"] == 1 and row["subject"] == sent["subject"]
            assert row["result_id"] == original["message_id"] and row["target"] == original["subject"]["ehr_patient"]
            assert row["peer_result"] == "linked"

    with site("practice"), patch.dict(frappe.conf, **config), patch.object(peer, "exchange", side_effect=AssertionError):
        _request()
        with patch.object(peer, "read_result", side_effect=AssertionError):
            for patient, sent in zip((changed, chart_changed), messages, strict=True):
                receipt = ehr_staff.reconcile(dict(patient_id=patient), **options)
                assert receipt == dict(link_id=sent["link_id"], status="comparison_required")
        assert len(peer.requests) == before
        assert not frappe.db.count("OpenPractice Billing Case") and not frappe.db.count("OpenPractice Claim Batch")
        report("site-recovery", patient_edit="comparison_required", chart_edit="comparison_required",
               correlated_results=2, revoked_during_lookup_held=True, redispatches=0, reopened=2, billing_cases=0,
               claim_batches=0, audit_events=audit.verify_practice(route.practice_id))


def _held_ticket(options, patient):
    from open_practice.registry import ehr_staff

    view = ehr_staff.compare_recovered(dict(patient_id=patient), **options)
    assert view["mode"] == "comparison_required"
    assert view["practice"] == view["ehr"] and set(view["ehr"]) == {"name", "birth_date", "administrative_sex"}
    return dict(comparison=view["comparison"], confirmed=True)


def _interrupt_comparison(site, options, changed, chart_changed, grant):
    from open_practice.registry import ehr_staff

    peer, route = options["peer"], options["route"]
    check = TestCase()
    ticket = _held_ticket(options, changed)
    with check.assertRaises(ApiFault):
        ehr_staff.confirm_recovered(dict(ticket, confirmed=False), **options)

    lookup = peer.linked_demographics

    def edit(*args):
        _other_connection(site, lambda: _edit(route, changed, "Synthetic-Newest"))
        return lookup(*args)

    def revoke(*args):
        _other_connection(site, lambda: frappe.db.set_value("Registry Staff Grant", grant, "active", 0))
        return lookup(*args)

    with patch.object(peer, "linked_demographics", edit), check.assertRaisesRegex(ApiFault, "refresh_search"):
        ehr_staff.confirm_recovered(ticket, **options)
    with check.assertRaisesRegex(ApiFault, "refresh_search"):
        ehr_staff.confirm_recovered(ticket, **options)
    stale = _held_ticket(options, chart_changed)
    peer.patients["OC-EDIT"]["revision"] = "rev-3"
    with check.assertRaisesRegex(ApiFault, "refresh_search"):
        ehr_staff.confirm_recovered(stale, **options)
    current = _held_ticket(options, chart_changed)
    with patch.object(peer, "linked_demographics", revoke), check.assertRaises(frappe.PermissionError):
        ehr_staff.confirm_recovered(current, **options)
    frappe.db.set_value("Registry Staff Grant", grant, "active", 1)
    frappe.db.commit()
    assert not frappe.db.sql("SELECT 1 FROM ehr_patient_link_outbox")
    assert frappe.db.sql("SELECT COUNT(*) FROM ehr_patient_link_hold")[0][0] == 2
    frappe.db.rollback()


def _confirm_after_change(site, options, config, staff, grant, changed, chart_changed, report):
    from open_practice.registry import audit, ehr_staff

    peer, route = options["peer"], options["route"]
    before = len(peer.requests)
    messages = peer.requests[-2:]
    with site("practice"), patch.dict(frappe.conf, **config):
        _request()
        journal = SiteLinkJournal(route, key=options["key"])
        _interrupt_comparison(site, options, changed, chart_changed, grant)
        originals = [journal.entry(sent["link_id"]) for sent in messages]
        assert all(row["state"] == "comparison_required" for row in originals)
        tickets = [_held_ticket(options, patient) for patient in (changed, chart_changed)]
        second_tab = _held_ticket(options, changed)
        receipts = [ehr_staff.confirm_recovered(ticket, **options) for ticket in tickets]
        with TestCase().assertRaises(EhrRefusal):
            ehr_staff.confirm_recovered(second_tab, **options)

    with site("practice"), patch.dict(frappe.conf, **config):
        _request()
        journal = SiteLinkJournal(route, key=options["key"])
        _edit(route, changed, "Synthetic-Later")
        sequence = audit.verify_practice(route.practice_id)
        projections = frappe.db.sql("SELECT patient_key,ordinal FROM ehr_patient_projection ORDER BY patient_key")
        # The audit reader takes the practice lock. Release it before
        # replaying on the staff service's independent connection.
        frappe.db.rollback()
        for row, ticket, receipt, version in zip(originals, tickets, receipts, (3, 1), strict=True):
            assert receipt == dict(link_id=row["link_id"], status="active")
            assert ehr_staff.confirm_recovered(ticket, **options) == receipt
            current = journal.entry(row["link_id"])
            assert all(current[k] == value for k, value in row.items() if k != "state")
            decision = current["recheck"]
            assert decision["actor"] == staff and decision["version"] == version and decision["confirmed_at"]
            assert bool(decision["update_id"]) == (version == 3)
        frappe.db.rollback()
        assert sequence == audit.verify_practice(route.practice_id)
        assert projections == frappe.db.sql("SELECT patient_key,ordinal FROM ehr_patient_projection ORDER BY patient_key")
        assert not frappe.db.sql("SELECT 1 FROM ehr_patient_link_hold")
        job, = frappe.db.sql("SELECT link_id,ordinal,message_id,sealed FROM ehr_patient_link_outbox")
        assert job[0] == messages[0]["link_id"] and job[1] == 3 and "Synthetic-Newest" not in job[3]
        msg = json.loads(journal.cipher.decrypt(job[3].encode()))
        assert msg["link_id"] == job[0] and msg["message_id"] == job[2]
        assert msg["subject"] == peer.replies[messages[0]["message_id"]][1]["subject"]
        assert msg["payload"]["changed_fields"] == ["preferred_name"]
        assert msg["payload"]["snapshot"]["preferred_name"] == "Synthetic-Newest"
        assert msg["payload"]["provenance"]["reason"] == "republish_after_review"
        assert len(peer.requests) == before
        assert not frappe.db.count("OpenPractice Billing Case") and not frappe.db.count("OpenPractice Claim Batch")
        report("site-recheck", explicit=True, preserved=2, decisions=2, stale_patient_blocked=True,
               stale_chart_blocked=True, revoked_grant_blocked=True, competing_ticket_blocked=True,
               reopened=2, redispatches=0, queued=1, queued_version=3, sealed=True, replay_after_edit=True,
               billing_cases=0, claim_batches=0, audit_events=audit.verify_practice(route.practice_id))


def _revoke_before_receipt(site, options, patient, report):
    from open_practice.registry import ehr_staff

    _request()
    _changed_during_exchange(site, options, patient)
    held = ehr_staff.reconcile(dict(patient_id=patient), **options)
    assert held["status"] == "comparison_required"
    ticket = _held_ticket(options, patient)
    uid = held["link_id"]
    receipt = SiteLinkJournal.receipt

    def interrupted(journal, link_id, **kwargs):
        assert link_id == uid
        journal.cursor.execute("SELECT ordinal FROM ehr_patient_link_outbox WHERE link_id=%s", (uid,))
        assert journal.cursor.fetchone()[0] == 2
        # Simulate a terminal marker arriving on an independent connection
        # during the last, still uncommitted receipt read.
        _other_connection(site, lambda: frappe.db.sql(
            "INSERT INTO ehr_revoked(pair,uid,effective_end) VALUES(%s,%s,1)", (journal.channel, uid)
        ))
        return receipt(journal, uid, **kwargs)

    with patch.object(SiteLinkJournal, "receipt", interrupted), TestCase().assertRaises(EhrRefusal):
        ehr_staff.confirm_recovered(ticket, **options)
    frappe.db.rollback()
    journal = SiteLinkJournal(options["route"], key=options["key"])
    assert journal.receipt(uid)["status"] == "revoked"
    assert frappe.db.sql("SELECT 1 FROM ehr_patient_link WHERE link_id=%s AND state='comparison_required' "
                         "AND active_patient IS NULL AND active_target IS NULL", (uid,))
    assert frappe.db.sql("SELECT 1 FROM ehr_patient_link_hold WHERE link_id=%s", (uid,))
    assert not frappe.db.sql("SELECT 1 FROM ehr_patient_link_outbox WHERE link_id=%s", (uid,))
    report("site-recheck-revoked", independent_connection=True, rolled_back=True, active=0, queued=0)


def _registry(site, trial, key, report):
    from open_practice.registry import audit, ehr_staff

    peer = trial.chart
    peer.patients["OC-STAFF"] = dict(peer.patients["OC-1"], id="OC-STAFF")
    route = peer.route
    options = dict(route=route, peer=peer, key=key)
    with TemporaryDirectory() as directory:
        config = dict(registry_audit_key=token_bytes(32).hex(), registry_audit_anchor_dir=directory)
        with site("practice"), patch.dict(frappe.conf, **config):
            staff, grants, (patient, other, changed, chart_changed, terminal) = _seed_staff(route)
            selection = dict(patient_id=patient, mode="link_existing", ehr_patient_id="OC-STAFF")
            _authorize_cases(options, grants, selection, other)
            _effective_and_audit(options, selection)
            _preserve_savepoint(options, selection)
            _revoke_during_comparison(site, options, selection, grants[1])
            _activity(route, patient, seed=True)
            consent, receipt = _staff_run(options, staff, selection)
            before = len(peer.requests)

        with site("practice"), patch.dict(frappe.conf, **config):
            _request()
            with patch.object(peer, "exchange", side_effect=AssertionError):
                assert ehr_staff.confirm(consent, **options) == receipt and len(peer.requests) == before
            assert SiteLinkJournal(route, key=key).entry(receipt["link_id"])["actor"] == staff
            _activity(route, patient)
            _activity(route, changed, seed=True)
            _changed_during_exchange(site, options, changed)
            _activity(route, changed)
            sequence = audit.verify_practice(route.practice_id)
            assert sequence > 0
            assert not frappe.db.count("OpenPractice Billing Case") and not frappe.db.count("OpenPractice Claim Batch")
            report("site-staff", human=True, grants=2, wrong_office_held=True, quarantine_held=True,
                   stale_consent_held=True, snapshot_version=2, receipt_reopened=True, changed_after_delivery="pending",
                   audit_events=sequence, distinct_audit_targets=2, dated_activation=True, independent_edits=True,
                   revoked_grant_held=True, caller_savepoint_preserved=True,
                   removal_blocked=["active", "pending"], billing_cases=0, claim_batches=0)
        with site("practice"), patch.dict(frappe.conf, **config):
            _request()
            _changed_chart(options, chart_changed)
        _recover_after_change(site, options, config, staff, grants[1], changed, chart_changed, report)
        with patch.object(peer, "exchange", side_effect=AssertionError), patch.object(peer, "read_result", side_effect=AssertionError):
            _confirm_after_change(site, options, config, staff, grants[1], changed, chart_changed, report)
        with site("practice"), patch.dict(frappe.conf, **config):
            _revoke_before_receipt(site, options, terminal, report)


if __name__ == "__main__":
    import ehr_site_qa as bench
    from open_practice import ehr_links

    bench.opt_in()
    os.chdir(bench.SITES)
    bench.bootstrap()
    schema_path = Path(ehr_links.__file__).parent / "ehr_contracts/openpractice-ehr-patient-link-1.0.schema.json"
    exercise(bench.site, schema_path, lambda phase, **counts: print(phase, counts))
