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
        from ehr_correction_fixture import CorrectionChart
        trial.chart = CorrectionChart("chart-test", schema)
        key = token_bytes(32)
        with site("practice"):
            cfg = frappe.conf.ehr_exchange
            trial.chart.route = replace(trial.chart.route, practice_issuer=cfg["practice"], ehr_issuer=cfg["chart"])
            trial.chart.patients["OC-1"]["issuer"] = cfg["chart"]
            route = trial.chart.route
            install_tables()
            assert not frappe.db.sql("SELECT 1 FROM ehr_patient_link")
            # Recreate the previous uniqueness rule on this empty disposable table.
            frappe.db.sql_ddl("ALTER TABLE ehr_patient_link_outbox DROP INDEX ehr_update_cause, "
                              "DROP COLUMN cause, ADD UNIQUE INDEX link_id(link_id,ordinal)")
            install_tables()
            install_tables()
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

    staff = patients.create_person(practice, registration(dict(given=["Synthetic"], family="Registrar Demo")))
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


def _request(user=_USER):
    from werkzeug.wrappers import Request

    sid, csrf = uuid4().hex, uuid4().hex
    frappe.set_user(user)
    frappe.local.session = frappe._dict(user=user, sid=sid, data=frappe._dict(csrf_token=csrf))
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


def _post(endpoint, body, *, key=None, fail=False, user=_USER, include_key=True):
    from werkzeug.wrappers import Request

    _request(user)
    headers = dict(frappe.local.request.headers)
    if include_key:
        headers["Idempotency-Key"] = key or uuid4().hex
    frappe.local.request = Request.from_values(method="POST", json={"request": body}, headers=headers)
    frappe.local.response = frappe._dict()
    result = endpoint()
    if fail:
        expected = "temporarily_unavailable" if fail is True else fail
        assert result["status"] == "error" and result["code"] == expected, result.get("code")
        return
    assert result["status"] == "ok", result.get("code")
    return result["result"]


def _outbound(uid):
    frappe.db.rollback()
    return frappe.db.sql(
        "SELECT message_id,ordinal,state,attempts,sealed FROM ehr_patient_link_outbox WHERE link_id=%s ORDER BY ordinal",
        (uid,))


def _rollback_and_edit(options, patient, uid, staff, report):
    from open_practice.registry import audit, patients
    from open_practice.registry.api import v1

    practice, peer = options["route"].practice_id, options["peer"]
    current = patients.get_patient(practice, patient)
    payload = dict(practice_id=practice, patient_id=patient, expected_revision=current["revision"],
                   reason_code="patient_reported", changes=dict(preferred_name="Synthetic-Changed-Again"))
    key = uuid4().hex
    before = audit.verify_practice(practice)
    original = frappe.db.sql("SELECT * FROM ehr_patient_projection ORDER BY patient_key")
    frappe.db.rollback()
    enqueue = SiteLinkJournal.enqueue
    attempts = []

    def interrupt(journal, message):
        enqueue(journal, message)
        attempts.append(message["message_id"])
        raise RuntimeError("synthetic failure after enqueue")

    with (patch.object(peer, "access", side_effect=AssertionError),
          patch.object(peer, "publish", side_effect=AssertionError)):
        with patch.object(SiteLinkJournal, "enqueue", interrupt):
            _post(v1.update_patient, payload, key=key, fail=True)
        assert len(attempts) == 1
        assert not frappe.db.sql("SELECT 1 FROM ehr_patient_link_outbox WHERE link_id=%s", (uid,))
        assert current == patients.get_patient(practice, patient)
        assert audit.verify_practice(practice) == before
        assert frappe.db.sql("SELECT * FROM ehr_patient_projection ORDER BY patient_key") == original
        assert not _outbound(uid)
        result = _post(v1.update_patient, payload, key=key)
        assert result["preferred_name"] == "Synthetic-Changed-Again"
        _post(v1.update_patient, payload, key=key)
        job, = _outbound(uid)
        assert job[1:4] == (3, "pending", 0) and "Synthetic" not in job[4]
        journal = SiteLinkJournal(options["route"], key=options["key"])
        sent = json.loads(journal.cipher.decrypt(job[4].encode()))
        assert sent["payload"]["provenance"] == dict(actor_ref=staff, source="staff", reason="patient_reported_change")
        assert sent["payload"]["changed_fields"] == ["preferred_name"]
        assert not {"coverages", "guarantor", "party_id", "revision"} & sent["payload"]["snapshot"].keys()
        _post(v1.update_patient, dict(payload, expected_revision=result["revision"]))
        assert _outbound(uid) == (job,)
    report("site-outbox", native_update=True, rollback=True, patient_unchanged=True, audit_unchanged=True,
           ordinal_unchanged=True, retry_count=1, queued=1, version=3, no_inline_delivery=True,
           same_value_skipped=True, sealed=True, patient_reported=True)
    return job[0]


def _dispatch_site(options, uid, staff, key, report):
    from open_practice.registry.ehr_delivery import SiteDelivery

    peer = options["peer"]
    send = peer.publish

    def worker():
        return SiteDelivery(**options, owner_roster=staff, max_attempts=3)

    def lose(message):
        send(message)
        raise TimeoutError()

    with patch.object(peer, "publish", lose):
        assert worker().deliver(key) == "pending"
    message, = peer.updates
    assert message["message_id"] == key and message["link_id"] == uid
    assert _outbound(uid)[0][2:4] == ("pending", 1)

    def wrong(message):
        return dict(send(message), correlation_id=str(uuid4()))

    with patch.object(peer, "publish", wrong):
        assert worker().deliver(key) == "pending"
    frappe.db.rollback()
    assert not frappe.db.sql("SELECT 1 FROM ehr_patient_update_receipt WHERE original=%s", (key,))
    assert worker().deliver(key) == "duplicate"
    assert worker().deliver(key) == "skipped"
    assert peer.updates == [message] * 3
    assert peer.applied[uid]["preferred_name"] == "Synthetic-Changed-Again"
    assert _outbound(uid)[0][2:4] == ("acknowledged", 3)
    assert frappe.db.sql("SELECT result FROM ehr_patient_update_receipt WHERE original=%s", (key,)) == (("duplicate",),)
    report("site-delivery", lost_reply=True, wrong_correlation_refused=True, attempts=3,
           same_envelope=True, receipts=1, result="duplicate", applied_version=peer.versions[uid])


def _inherited_flags(options, patient, uid, staff, report):
    """An active A-B edge and retained B-C pair share only C's restrictions."""
    from open_practice.registry import ehr_staff, patients, same_person
    from open_practice.registry.api import v1
    from open_practice.registry.ehr_delivery import SiteDelivery
    from open_practice.registry.frappe_context import authorize_request

    route, peer = options["route"], options["peer"]
    practice, office = route.practice_id, route.office_id
    parent = patients.get_patient(practice, patient)["party_id"]

    def person(name):
        return patients.parse_registration(dict(legal_name=dict(given=["Synthetic"], family=f"Demo {name}"),
                                                birth_date="1991-01-01", administrative_sex="female"))

    middle = patients.create_person(practice, person("Middle")).name
    other = patients.create_patient(practice, office, person("Other"))
    frappe.db.commit()
    _post(v1.change_patient_fact, dict(
        practice_id=practice, patient_id=other["patient_id"], expected_revision=other["revision"],
        fact_kind="communication_instruction", action="create", effective_on="2025-01-01",
        values=dict(restrictions=["no_voicemail"], source_ref=uuid4().hex,
                    alternate_channels=dict(email=dict(address="synthetic-unshared@example.invalid")))))
    # Seed only the topology. This probe exercises the registry projection
    # boundary, independently of the split review's signing workflow.
    def protect(left, right, state):
        first, second = sorted((left, right))
        frappe.get_doc(dict(doctype=same_person.PAIR_PROTECTION, name=uuid4().hex, practice=practice,
                            party_a=first, party_b=second, split_review=uuid4().hex, state=state)).db_insert()

    protect(middle, other["party_id"], "retained")
    actor = authorize_request(practice_id=practice, capability="patient.read", office_id=office, for_update=True)
    assert actor.roster_id == staff
    pair = tuple(sorted((parent, middle)))

    def observe(expected):
        frappe.db.commit()
        job = _outbound(uid)[-1]
        assert job[2] == "pending"
        assert SiteDelivery(**options, owner_roster=staff, max_attempts=3).deliver(job[0]) == "applied"
        sent = peer.updates[-1]["payload"]
        assert sent["changed_fields"] == ["confidential_communication"]
        assert sent["snapshot"]["confidential_communication"]["restrictions"] == expected
        assert "unshared" not in str(sent)

    with ehr_staff.publishing_group(actor, pair):
        edge = frappe.get_doc(dict(doctype=same_person.EDGE, practice=practice, party_a=pair[0], party_b=pair[1],
                                   signer=staff, opened_at="2025-01-01", evidence_ref=uuid4().hex)).insert(
                                       ignore_permissions=True, set_name=uuid4().hex)
    observe(["no_home_mail", "no_voicemail"])
    with ehr_staff.publishing_group(actor, pair):
        frappe.db.set_value(same_person.EDGE, edge.name, "ended_at", "2025-02-01")
        protect(*pair, "open")
    observe(["no_home_mail"])
    report("site-inheritance", added=True, removed=True, alternate_withheld=True)


def _edit_cases(options, patient, uid, staff, report):
    from open_practice.registry import patients
    from open_practice.registry.api import v1
    from open_practice.registry.ehr_delivery import SiteDelivery

    route, peer = options["route"], options["peer"]
    practice = route.practice_id
    ids = dict(practice_id=practice, patient_id=patient)

    def edit(endpoint, **changes):
        current = patients.get_patient(practice, patient)
        return _post(endpoint, dict(ids, expected_revision=current["revision"], **changes))

    def latest(state):
        job = _outbound(uid)[-1]
        assert job[2] == state
        return job[0]

    def worker(limit=3):
        return SiteDelivery(**options, owner_roster=staff, max_attempts=limit)

    def alerts():
        # Start a new registry request after the independent worker committed.
        frappe.db.rollback()
        return _post(v1.read_patient, dict(ids, include_staff_actions=True)).get("ehr_delivery_alerts", [])

    edit(v1.change_patient_fact, fact_kind="postal_address", action="create", effective_on="2025-03-01",
         values=dict(use="home", lines=["1 Synthetic Way"], city="Denver", region="CO", country="US",
                     postal_code="80202", preferred=True))
    assert worker().deliver(latest("pending")) == "applied"
    address = peer.updates[-1]["payload"]
    assert address["demographic_version"] == 4 and address["changed_fields"] == ["address"]
    assert address["snapshot"]["address"][0]["state"] == "CO"

    edit(v1.deactivate_patient, effective_on="2025-04-01", reason_code="no_longer_a_patient")
    assert worker().deliver(latest("pending")) == "applied"
    inactive = peer.updates[-1]["payload"]
    assert inactive["changed_fields"] == ["administrative_status"]
    assert inactive["snapshot"]["administrative_status"] == "inactive"
    assert "deactivation_reason" not in str(inactive) and "no_longer_a_patient" not in str(inactive)
    edit(v1.reactivate_patient, effective_on="2025-05-01", reason_code="resumed_care")
    assert worker().deliver(latest("pending")) == "applied"
    assert peer.applied[uid]["administrative_status"] == "active"
    report("site-contact", address=True, inactive=True, reactivated=True, no_private_reason=True)

    def privacy(email):
        return edit(v1.change_patient_fact, fact_kind="communication_instruction", action="create",
                    effective_on="2025-06-01", values=dict(restrictions=["no_home_mail"], source_ref=uuid4().hex,
                                                         alternate_channels=dict(email=dict(address=email))))

    privacy("first@example.invalid")
    stale = latest("pending")
    second = privacy("second@example.invalid")
    blocked = latest("blocked")
    assert worker().deliver(stale) == "skipped"
    edit(v1.update_patient, changes=dict(preferred_name="Synthetic-DuringHold"))
    assert latest("blocked") == blocked and len(alerts()) == 1
    edit(v1.change_patient_fact, fact_kind="communication_instruction", action="deactivate",
         fact_id=second["fact"]["fact_id"], effective_on="2025-07-01")
    assert worker().deliver(latest("pending")) == "applied"
    assert not alerts() and peer.applied[uid]["preferred_name"] == "Synthetic-DuringHold"
    repair = peer.updates[-1]["payload"]
    assert repair["changed_fields"] == ["confidential_communication", "preferred_name"]
    assert not repair["identity_significant"] and repair["provenance"]["reason"] == "staff_correction"
    policy = peer.applied[uid]["confidential_communication"]
    assert policy["restrictions"] == ["no_home_mail"]
    assert policy["alternate_telecom"][0]["value"] == "first@example.invalid"

    _inherited_flags(options, patient, uid, staff, report)
    edit(v1.update_patient, changes=dict(preferred_name="Synthetic-Offline"))
    with patch.object(peer, "publish", side_effect=TimeoutError):
        assert worker(1).deliver(latest("pending")) == "work"
    assert latest("work")
    work, = alerts()
    assert work["result"] == "work" and work["owner"] == staff and work["ehr_issuer"] == route.ehr_issuer
    # The registry accepts work addresses. The pinned chart contract only
    # represents home and mailing. Preserve changes made before repair.
    other = dict(use="work", lines=["2 Synthetic Way"], city="Denver", region="CO", country="US",
                 postal_code="80202", preferred=False)
    created = edit(v1.change_patient_fact, fact_kind="postal_address", action="create", effective_on="2025-08-01",
                   values=other)
    unsupported = latest("blocked")
    edit(v1.update_patient, changes=dict(birth_date="1990-04-06"), reason_code="verified_correction")
    assert latest("blocked") != unsupported
    assert [alert["result"] for alert in alerts()] == ["blocked"]
    edit(v1.change_patient_fact, fact_kind="postal_address", action="revise", effective_on="2025-09-01",
         fact_id=created["fact"]["fact_id"], values=dict(other, use="mailing"))
    assert worker().deliver(latest("pending")) == "identity_review"
    repaired = peer.updates[-1]["payload"]
    assert repaired["identity_significant"]
    assert repaired["changed_fields"] == ["address", "birth_date", "preferred_name"]
    assert [alert["result"] for alert in alerts()] == ["identity_review"]
    saved = _outbound(uid)
    from open_practice.site import registry_binding_fingerprint
    binding = registry_binding_fingerprint(practice, patient)

    def ordinal():
        return frappe.db.sql("SELECT ordinal FROM ehr_patient_projection WHERE patient_key=%s", (binding,))[0][0]

    before = ordinal()
    edit(v1.update_patient, changes=dict(preferred_name="Synthetic-AfterHold"))
    edit(v1.update_patient, changes=dict(preferred_name="Synthetic-StillHeld"))
    assert ordinal() == before + 2
    assert _outbound(uid) == saved and not peer.links.get(uid)
    assert not frappe.db.count("OpenPractice Billing Case") and not frappe.db.count("OpenPractice Claim Batch")
    report("site-publication", privacy_blocked=True, repeat_edit=True, repaired=True, owner_alert=True,
           invalid_address_blocked=True, single_alert=True, intervening_identity_preserved=True,
           identity_review=True, held_edits_stopped=True, held_versions=2, billing_cases=0, claim_batches=0)


def _held_decisions(options, patient, uid, staff, report):
    from open_practice.registry import audit, patients
    from open_practice.registry.api import v1
    from open_practice.registry.ehr_delivery import SiteDelivery
    from open_practice.registry.ehr_hold_store import ReviewJournal

    route, chart = options["route"], options["peer"]
    ids = dict(practice_id=route.practice_id, patient_id=patient)

    def worker():
        return SiteDelivery(**options, owner_roster=staff, max_attempts=3)

    def receive(message):
        return worker().receive_review(message, access=chart.access(patient))

    def change(**fields):
        frappe.db.rollback()
        current = patients.get_patient(route.practice_id, patient)
        return _post(v1.update_patient, dict(ids, expected_revision=current["revision"],
                                             changes=fields, reason_code="verified_correction"))

    def read():
        frappe.db.rollback()
        return _post(v1.read_patient, dict(ids, include_staff_actions=True))

    def pending():
        return [job[0] for job in _outbound(uid) if job[2] == "pending"]

    ticket = chart.compare(uid)
    original = _outbound(uid)
    decision = chart.decide(ticket, "confirm")
    # The EHR reviewed the held snapshot. The newer administrative edits
    # must be sent separately, never implicitly applied by the confirmation.
    assert chart.applied[uid]["preferred_name"] != "Synthetic-StillHeld"
    with patch.object(ReviewJournal, "remember_review", side_effect=RuntimeError), TestCase().assertRaises(RuntimeError):
        receive(decision)
    assert _outbound(uid) == original
    assert read()["ehr_delivery_alerts"][0]["result"] == "identity_review"
    receipt = receive(decision)
    assert receipt["payload"]["result"] == "received" and receipt["correlation_id"] == decision["message_id"]
    assert receive(decision) == receipt
    key, = pending()
    assert len(_outbound(uid)) == len(original) + 1
    assert worker().deliver(key) == "applied"
    update = chart.updates[-1]["payload"]
    assert update["demographic_version"] == ticket["version"] + 2
    assert update["changed_fields"] == ["preferred_name"] and update["provenance"]["reason"] == "republish_after_review"
    assert chart.applied[uid]["preferred_name"] == "Synthetic-StillHeld"
    assert "ehr_delivery_alerts" not in read()
    report("site-confirm", compared=ticket["version"], republished=update["demographic_version"],
           rolled_back=True, replay=True, one_new_message=True, consumed=True)

    # Reassert the original DOB after the peer has already confirmed a different DOB.
    change(birth_date="1990-04-07")
    key, = pending()
    assert worker().deliver(key) == "identity_review"
    rejection = chart.decide(chart.compare(uid), "reject")
    ack = receive(rejection)
    assert ack["payload"]["result"] == "received"
    change(preferred_name="Synthetic-Newer")
    assert receive(rejection) == ack
    late = chart._send(uid, "link.review_resolved", dict(review_id=rejection["payload"]["review_id"],
                       outcome="confirmed", resolved_by="chart-reviewer"))
    with TestCase().assertRaises(EhrRefusal):
        receive(late)
    assert not pending()
    record = read()
    work, = record["ehr_delivery_alerts"]
    assert work["result"] == "hold_rejected" and work["owner"] == staff
    assert work["reason"] == "date_of_birth_not_confirmed"
    assert work["version"] == update["demographic_version"] + 2 and "1990" not in str(work)
    assert "ehr_reassert" not in record["staff_actions"]
    request = dict(ids, link_id=uid, review_id=work["review_id"], demographic_version=work["version"])
    command = v1.reassert_ehr_birth_date
    _post(command, request, fail="permission_denied")
    frappe.get_doc(dict(doctype="Registry Staff Grant", roster_binding=staff, role="reviewer",
                        office=route.office_id, capability="patient.ehr.review", active=1)).insert(ignore_permissions=True)
    frappe.db.commit()
    assert "ehr_reassert" in read()["staff_actions"]
    _post(command, dict(request, birth_date="1990-01-01"), fail="invalid_request")
    _post(command, dict(request, demographic_version=work["version"] - 1), fail="stale_revision")
    assert not pending()
    before = audit.verify_practice(route.practice_id)
    frappe.db.rollback()
    with patch.object(v1, "_record", side_effect=RuntimeError):
        _post(command, request, fail=True)
    assert audit.verify_practice(route.practice_id) == before and not pending()
    assert read()["ehr_delivery_alerts"] == [work]

    # The ordinary publication fixture already has an alternate email address.
    # A conflicting one must keep the hold without taking away local repair.
    def instruction(action, effective_on, **fields):
        current = patients.get_patient(route.practice_id, patient)
        return _post(v1.change_patient_fact, dict(ids, expected_revision=current["revision"],
                     fact_kind="communication_instruction", action=action, effective_on=effective_on, **fields))

    conflict = instruction("create", "2025-08-01", values=dict(
        restrictions=["no_home_mail"], source_ref=uuid4().hex,
        alternate_channels=dict(email=dict(address="conflicting@example.invalid"))))
    alert, = read()["ehr_delivery_alerts"]
    assert alert["result"] == "hold_rejected" and alert["review_id"] == work["review_id"]
    unchanged = _outbound(uid)
    _post(command, dict(request, demographic_version=alert["version"]), fail="action_held")
    assert frappe.local.response["http_status_code"] == 409 and _outbound(uid) == unchanged
    instruction("deactivate", "2025-09-01", fact_id=conflict["fact"]["fact_id"])
    repaired, = read()["ehr_delivery_alerts"]
    assert repaired["review_id"] == work["review_id"] and not pending()
    request["demographic_version"] = repaired["version"]
    report("site-reassert-conflict", held=True, no_outbound=True, repaired=True, status=409)

    # A contact becomes effective across a day boundary with no subsequent edit.
    from open_practice.registry import ehr_staff

    def address(action, date, values, **more):
        current = patients.get_patient(route.practice_id, patient)
        return _post(v1.change_patient_fact, dict(ids, expected_revision=current["revision"],
                     fact_kind="postal_address", action=action, effective_on=date, values=values, **more))

    destination = dict(use="mailing", lines=["3 Synthetic Way"], city="Denver", region="CO", country="US",
                       postal_code="80202", preferred=False)
    with patch.object(ehr_staff, "practice_calendar_day", return_value="2025-10-01"):
        address("create", "2025-11-01", destination)
        assert read()["ehr_delivery_alerts"][0]["version"] == request["demographic_version"]
    with patch.object(ehr_staff, "practice_calendar_day", return_value="2025-11-02"):
        _post(command, request, fail="refresh_search")
        refreshed, = read()["ehr_delivery_alerts"]
        assert refreshed["version"] == request["demographic_version"] + 1
        _post(command, request, fail="stale_revision")
        request["demographic_version"] = refreshed["version"]
        before = audit.verify_practice(route.practice_id)
        frappe.db.rollback()
        prior = _outbound(uid)
        _post(command, request, include_key=False, fail="invalid_request")
        assert frappe.local.response["http_status_code"] == 400 and _outbound(uid) == prior
        assert audit.verify_practice(route.practice_id) == before
        frappe.db.rollback()
        # The outbox can be committed before the independent checkpoint is published.
        retry_key = uuid4().hex
        responses = []

        def interrupted_command():
            responses.append(command())
            return responses[-1]

        with patch.object(audit, "_append_checkpoint", side_effect=OSError) as interrupted:
            _post(interrupted_command, request, key=retry_key, fail="outcome_indeterminate")
        interrupted.assert_called_once()
        assert frappe.local.response["http_status_code"] == 503
        assert set(responses[0]) == {"request_id", "status", "code"}
        with TestCase().assertRaises(audit.AuditUnavailable):
            audit.verify_practice(route.practice_id)
        frappe.db.rollback()
        sealed = _outbound(uid)
        assert len(pending()) == 1
        _post(command, dict(request, demographic_version=refreshed["version"] - 1),
              key=retry_key, fail="idempotency_conflict")
        for capability in ("patient.ehr.review", "patient.update", "patient.read"):
            grant = frappe.db.get_value("Registry Staff Grant", {
                "roster_binding": staff, "office": route.office_id, "capability": capability,
            }, "name")
            assert grant
            frappe.db.set_value("Registry Staff Grant", grant, "active", 0)
            frappe.db.commit()
            _post(command, request, key=retry_key, fail="permission_denied")
            assert frappe.local.response["http_status_code"] == 403 and _outbound(uid) == sealed
            assert len(audit._event_rows(route.practice_id, after=before)) == 1
            frappe.db.rollback()
            frappe.db.set_value("Registry Staff Grant", grant, "active", 1)
            frappe.db.commit()
        assert _post(command, request, key=retry_key) == {"status": "queued"}
    assert audit.verify_practice(route.practice_id) == before + 2
    actions = [json.loads(row["metadata"])["action"] for row in audit._event_rows(route.practice_id, after=before)]
    assert actions == ["reassert_ehr_birth_date", "replay_reassert_ehr_birth_date"]
    frappe.db.rollback()
    assert _outbound(uid) == sealed
    _post(command, request, fail="stale_revision")
    key, = pending()
    assert worker().deliver(key) == "identity_review"
    assert chart.updates[-1]["payload"]["provenance"] == dict(
        source="staff", actor_ref=staff, reason="reassertion_after_hold_rejected")
    payload = chart.updates[-1]["payload"]
    assert "birth_date" in payload["changed_fields"] and payload["identity_significant"]
    assert len(payload["snapshot"]["address"]) == 3
    assert receive(rejection) == ack
    fresh, = read()["ehr_delivery_alerts"]
    assert fresh["result"] == "identity_review" and not {"link_id", "review_id"} & fresh.keys()
    assert chart.holds[uid]["review"] != work["review_id"]
    # The old receipt cannot act on a later identity review.
    current = _outbound(uid)
    _post(command, request, key=retry_key, fail="stale_revision")
    assert _outbound(uid) == current and not pending()
    report("site-reassert", checkpoint_recovered=True, changed_intent_refused=True, revoked_refused=True,
           required_key=True, grants_rechecked=3, replay_audit=True, fresh_hold_protected=True, one_envelope=True,
           rejection_owned=True, unrelated_still_held=True, late_confirmation_refused=True,
           permission_checked=True, stale_blocked=True, one_audit=True, fresh_hold=True, old_replay_inert=True,
           audit_rollback=True, rollover=True, mixed_grants=True, confirmed_baseline=True)

    assert receive(chart.decide(chart.compare(uid), "reject"))["payload"]["result"] == "received"
    change(birth_date="1990-04-07")
    assert not pending()
    invalid = address("create", "2025-12-01", dict(destination, use="work", lines=["4 Synthetic Way"]))
    conflict, = read()["ehr_delivery_alerts"]
    prior = _outbound(uid)
    _post(command, dict(ids, link_id=uid, review_id=conflict["review_id"],
                        demographic_version=conflict["version"]), fail="action_held")
    assert frappe.local.response["http_status_code"] == 409 and _outbound(uid) == prior
    assert read()["ehr_delivery_alerts"] == [conflict]
    report("site-reassert-address", unrepresentable=True, status=409, rejection_preserved=True)
    assert change(birth_date="1990-04-06")["birth_date"] == "1990-04-06"
    assert not pending() and read()["ehr_delivery_alerts"][0]["result"] == "blocked"
    address("revise", "2025-12-05", dict(destination, lines=["4 Synthetic Way"]), fact_id=invalid["fact"]["fact_id"])
    key, = pending()
    assert worker().deliver(key) == "applied"
    assert chart.updates[-1]["payload"]["provenance"]["reason"] == "staff_correction"
    assert chart.applied[uid]["birth_date"] == "1990-04-06"
    assert "ehr_delivery_alerts" not in read()
    change(birth_date="1990-04-04")
    key, = pending()
    assert worker().deliver(key) == "identity_review"
    latest = chart.compare(uid)
    unknown = chart.decide(latest, "confirm")
    del unknown["payload"]["applied_version"]
    assert receive(unknown) == receive(unknown)
    again, = pending()
    assert again != key and worker().deliver(again) == "duplicate"
    assert chart.updates[-1]["payload"]["demographic_version"] == latest["version"]
    assert not pending() and "ehr_delivery_alerts" not in read()
    assert not frappe.db.count("OpenPractice Billing Case") and not frappe.db.count("OpenPractice Claim Batch")
    report("site-correction", same_value_held=True, corrected=True, work_closed=True, omitted_applied=True,
           same_ordinal=True, duplicate=True, blocked_correction_saved=True, repaired_once=True,
           billing_cases=0, claim_batches=0)


@contextmanager
def _clock(hour, *, minute=0):
    """Synthetic time in March 2026. Denver jumps forward on the eighth."""
    from datetime import datetime, timezone, timedelta
    from open_practice.registry import fact_commands, ehr_calendar

    instant = datetime(2026, 3, 8, tzinfo=timezone.utc) + timedelta(hours=hour, minutes=minute)
    local = fact_commands.practice_local_time
    with patch.object(fact_commands, "practice_local_time", side_effect=lambda p: local(p, now=instant)), \
            patch.object(ehr_calendar, "time", return_value=instant.timestamp()):
        yield


def _scheduled_pass(method="open_practice.registry.ehr_calendar.publish_due"):
    """Drive the registered job through Frappe's Scheduled Job Type wrapper."""
    from frappe.core.doctype.scheduled_job_type.scheduled_job_type import insert_events
    from open_practice import hooks

    assert method in frappe.get_hooks("scheduler_events")["cron"]["* * * * *"]
    frappe.set_user("Administrator")
    insert_events(hooks.scheduler_events)
    frappe.db.commit()
    name = frappe.db.get_value("Scheduled Job Type", {"method": method}, "name")
    assert name
    job = frappe.get_doc("Scheduled Job Type", name)
    assert job.frequency == "Cron" and job.cron_format == "* * * * *"
    with patch.object(job, "log_status", wraps=job.log_status) as log:
        job.execute()
        assert [item.args[0] for item in log.call_args_list] == ["Start", "Complete"]
    frappe.db.rollback()


def _old_approval(journal):
    # Recreate the original schema on the stable, unedited comparison.
    candidates = frappe.db.sql("SELECT evidence FROM ehr_patient_link WHERE state='active'")
    records = [journal._decode(item[0]) for item in candidates]
    old, = [item for item in records if item.get("recheck", {}).get("version") == 1]
    fields = old.pop("field_keys")
    uid = old["link_id"]
    frappe.db.sql("UPDATE ehr_patient_link SET evidence=%s WHERE link_id=%s", (journal._seal(old), uid))
    frappe.db.sql("UPDATE ehr_registry_link_index SET calendar_route=NULL WHERE link_id=%s", (uid,))
    frappe.db.commit()
    return uid, fields


def _calendar_site(options, patient, uid, staff, report):
    from open_practice import hooks
    from open_practice.registry import audit, ehr_calendar, patients
    from open_practice.registry.api import v1
    from open_practice.registry.ehr_delivery import SiteDelivery
    from open_practice.site import registry_binding_fingerprint

    route, peer = options["route"], options["peer"]
    practice = route.practice_id
    binding = registry_binding_fingerprint(practice, patient)
    consumer = SiteDelivery(**options, owner_roster=staff, max_attempts=3)

    def edit(endpoint, **changes):
        current = patients.get_patient(practice, patient)
        return _post(endpoint, dict(practice_id=practice, patient_id=patient,
                                    expected_revision=current["revision"], **changes))

    def ordinal():
        frappe.db.rollback()
        value = frappe.db.sql("SELECT ordinal FROM ehr_patient_projection WHERE patient_key=%s", (binding,))[0][0]
        frappe.db.rollback()
        return value

    def pending():
        return [x[0] for x in _outbound(uid) if x[2] == "pending"]

    def run():
        frappe.db.rollback()
        return frappe.get_attr("open_practice.registry.ehr_calendar.publish_due")()

    def deliver():
        key, = pending()
        assert consumer.deliver(key) == "applied"
        return peer.updates[-1]["payload"]

    assert "open_practice.registry.ehr_calendar.publish_due" in hooks.scheduler_events["cron"]["* * * * *"]
    assert run() == {}
    from datetime import datetime
    from zoneinfo import ZoneInfo
    autumn = datetime(2026, 11, 1, tzinfo=ZoneInfo("America/Denver"))
    assert ehr_calendar._next_day(autumn) - autumn.timestamp() == 25 * 3600
    old, fields = _old_approval(consumer.store)
    owners = {practice: {route.office_id: staff}}
    address = dict(use="mailing", lines=["5 Synthetic Way"], city="Denver", region="CO", country="US",
                   postal_code="80202", preferred=False)
    version = ordinal()
    before = len(peer.updates)
    with _clock(6, minute=59):
        edit(v1.change_patient_fact, fact_kind="postal_address", action="create", effective_on="2026-03-08",
             effective_through="2026-03-08", values=address)
        edit(v1.change_patient_fact, fact_kind="communication_instruction", action="create",
             effective_on="2026-03-08", effective_through="2026-03-08",
             values=dict(restrictions=["no_voicemail"], source_ref=uuid4().hex))
        assert ordinal() == version and not pending()
        with patch.dict(frappe.conf, registry_ehr_calendar_owners=owners):
            with patch.dict(frappe.conf, registry_ehr_journal_key=token_bytes(32).hex()), TestCase().assertRaises(EhrRefusal):
                run()
            first = run()
            checked = SiteLinkJournal(route, key=options["key"]).entry(old)
            assert checked["field_keys"] == fields
            # The independent recovery test left a later direct edit on a
            # different linked patient. Catch it up without touching this one.
            assert first == {"unchanged": 2, "queued": 1}, first
            sibling, = frappe.db.sql(
                "SELECT link_id,sealed FROM ehr_patient_link_outbox WHERE link_id<>%s AND ordinal=4", (uid,))
            assert sibling[0] != uid
            sent = consumer.store._decode(sibling[1])
            assert sent["payload"]["snapshot"]["preferred_name"] == "Synthetic-Later"
            assert sent["payload"]["changed_fields"] == ["preferred_name"]
            assert not run()
        assert ordinal() == version and not pending()
    with patch.dict(frappe.conf, registry_ehr_calendar_owners=owners):
        with _clock(7):
            enqueue = SiteLinkJournal.enqueue

            def interrupt(journal, message):
                enqueue(journal, message)
                raise RuntimeError("synthetic post-enqueue rollback")

            with patch.object(SiteLinkJournal, "enqueue", interrupt), TestCase().assertRaises(RuntimeError):
                run()
            assert ordinal() == version and not pending()
            assert not run()  # failed link backs off, other links progressed
        with _clock(7, minute=5):
            assert run()["queued"] == 1 and not run()
            assert ordinal() == version + 1 and len(peer.updates) == before
            start = deliver()
            assert start["changed_fields"] == ["address", "confidential_communication"]
            assert start["provenance"]["source"] == "integration" and start["provenance"]["actor_ref"] != staff
            assert start["provenance"]["reason"] == "status_change"
            assert "no_voicemail" in start["snapshot"]["confidential_communication"]["restrictions"]
            assert any(row["lines"] == address["lines"] for row in start["snapshot"]["address"])
        with _clock(29, minute=59):
            assert not run() and not pending()
        with _clock(30):
            _scheduled_pass()
            assert not run()
            end = deliver()
            assert end["changed_fields"] == start["changed_fields"] and ordinal() == version + 2
            assert "no_voicemail" not in end["snapshot"]["confidential_communication"]["restrictions"]
            assert not any(row["lines"] == address["lines"] for row in end["snapshot"]["address"])
            # Staff edits after midnight must also include any unobserved date effects.
            edit(v1.change_patient_fact, fact_kind="postal_address", action="create", effective_on="2026-03-10",
                 effective_through="2026-03-10", values=address)
            assert not pending()
        with _clock(54):
            edit(v1.update_patient, changes=dict(preferred_name="Synthetic-AfterMidnight"),
                 reason_code="verified_correction")
            assert "queued" not in run()
            assert deliver()["changed_fields"] == ["address", "preferred_name"]
            edit(v1.update_patient, changes=dict(birth_date="1990-04-03"), reason_code="verified_correction")
            key, = pending()
            assert consumer.deliver(key) == "identity_review"
            held = ordinal()
        with _clock(78):
            assert run()["held"] == 1 and not run()
            assert not pending() and ordinal() == held + 1
            decision = peer.decide(peer.compare(uid), "confirm")
            consumer.receive_review(decision, access=peer.access(patient))
            caught_up = deliver()
            assert caught_up["demographic_version"] == held + 1
            assert caught_up["changed_fields"] == ["address"] and not pending()
            assert audit.verify_practice(practice) > 0
            assert not frappe.db.count("OpenPractice Billing Case") and not frappe.db.count("OpenPractice Claim Batch")
    report("site-calendar", scheduled_job=True, legacy_restored=True, wrong_key_refused=True,
           sibling_caught_up=True, hook=True, off_by_default=True, before_midnight=True, rollback=True,
           one_message=True, contact=True, privacy=True, no_inline_delivery=True, expiry=True, dst_hours=23, autumn_hours=25,
           unchanged_repeat=True, edit_before_tick=True, held_locally=True, resumed_once=True,
           billing_cases=0, claim_batches=0)


def _recipient(route, role):
    from open_practice.registry import patients

    email = f"synthetic-chart-{role}@example.com"
    frappe.get_doc(dict(doctype="User", email=email, first_name="Synthetic", enabled=1,
                        send_welcome_email=0)).insert(ignore_permissions=True)
    identity = patients.parse_registration(dict(legal_name=dict(given=["Synthetic"], family=f"Demo {role}"),
                                                 birth_date="1980-05-01", administrative_sex="female"))
    person = patients.create_person(route.practice_id, identity)
    binding = frappe.get_doc(dict(doctype="Registry Roster Binding", practice=route.practice_id, user=email,
                                  party_id=person.name, actor_kind="human", active=1)).insert(ignore_permissions=True)
    for capability in ("patient.read", "patient.update", "patient.ehr.review"):
        grant = frappe.get_doc(dict(doctype="Registry Staff Grant", roster_binding=binding.name, role="reviewer",
                                    office=route.office_id, capability=capability, active=1)).insert(ignore_permissions=True)
    frappe.db.commit()
    return binding.name, email, grant.name


def _notice_query_plan(item):
    """Check the twice-migrated MariaDB queue with mostly settled synthetic work."""
    from open_practice.registry.ehr_resolution_delivery import _READY

    frappe.db.rollback()
    try:
        # Temporary rows never leave this transaction. Only the query plan reads them.
        frappe.db.sql(
            "INSERT INTO ehr_patient_correction "
            "(work_id,link_id,route_key,request_key,state,due,raised,resolution,delivery,evidence) "
            "SELECT UUID(),%s,%s,SHA2(UUID(),256),'declined',seq,0,UUID(),'received','fixture' "
            "FROM seq_1_to_1000", (item["link_id"], item["route_key"]))
        plan = frappe.db.sql("EXPLAIN " + _READY, (item["route_key"], 2147483647, 10), as_dict=True)
        assert any(row["table"] == "c" and row["key"] == "ehr_resolution_ready" for row in plan)
    finally:
        frappe.db.rollback()


def _correction_site(options, patient, uid, staff, report):
    from ehr_link_fixture import synthetic_legal_name
    from open_practice.registry import audit, patients, ehr_correction_site as site
    from open_practice.registry.api import v1
    from open_practice.registry.ehr_correction_store import CorrectionJournal
    from open_practice.registry.ehr_delivery import SiteDelivery

    route, peer = options["route"], options["peer"]
    practice = route.practice_id
    ids = dict(practice_id=practice, patient_id=patient)
    cover, cover_user, grant = _recipient(route, "cover")
    controller, controller_user, _ = _recipient(route, "controller")
    policy = dict(owner=staff, cover=cover, controller=controller, due_seconds=60)
    consumer = SiteDelivery(**options, owner_roster=staff, max_attempts=3)
    access = peer.access(patient)
    decide = v1.decide_ehr_correction
    name = synthetic_legal_name(corrected=True)

    def work(user=_USER):
        # Each staff request starts on a new database snapshot.
        frappe.db.rollback()
        record = _post(v1.read_patient, dict(ids, include_staff_actions=True), user=user)
        items = record.get("ehr_corrections", [])
        assert bool(items) == ("ehr_correction" in record["staff_actions"])
        return items

    def read():
        frappe.db.rollback()
        current = patients.get_patient(practice, patient)
        # End this simulated staff read before the independent peer transaction.
        frappe.db.rollback()
        return current

    def saved(key):
        journal = CorrectionJournal(route, options["key"], staff)
        with journal.transaction():
            return journal.correction(key)

    def verify_decision(work_id, reason):
        last, = audit._event_rows(practice, last=True)
        event = json.loads(last["metadata"])
        assert event["action"] == "decide_ehr_correction" and event["actor_id"] == staff
        assert event["subjects"] == [patient, work_id] and event["reason_code"] == reason

    def submit(message):
        return site.receive(message, route=route, peer=peer, access=access)

    def hold(dob):
        _post(v1.update_patient, dict(ids, expected_revision=read()["revision"],
                                     changes=dict(birth_date=dob), reason_code="verified_correction"))
        key, = [job[0] for job in _outbound(uid) if job[2] == "pending"]
        assert consumer.deliver(key) == "identity_review"
        return peer.compare(uid)

    assert site.escalate_due() == 0
    with patch.dict(frappe.conf, registry_ehr_corrections={practice: {route.office_id: policy}}), \
            patch.object(site, "_now", return_value=1000) as clock:
        ticket = hold("1990-04-08")
        original = read()
        proposal = peer.request(uid, dict(legal_name=name))
        with patch.object(CorrectionJournal, "remember", side_effect=RuntimeError), TestCase().assertRaises(RuntimeError):
            submit(proposal)
        with patch.object(CorrectionJournal, "enlisted", side_effect=AssertionError):
            assert work() == []
        with patch.dict(policy, cover="missing-roster"), TestCase().assertRaises(EhrRefusal):
            submit(proposal)
        ack = submit(proposal)
        request_id = proposal["payload"]["request_id"]
        assert ack["message_type"] == "correction.ack" and ack["correlation_id"] == proposal["message_id"]
        assert ack["payload"] == dict(request_id=request_id, result="received")
        clock.return_value += 59
        assert submit(proposal) == ack
        retry = dict(proposal, message_id=str(uuid4()))
        assert submit(retry)["correlation_id"] == retry["message_id"]
        assert site.escalate_due() == 0
        with patch.dict(frappe.conf, registry_ehr_journal_key=token_bytes(32).hex()):
            frappe.db.rollback()
            _post(v1.read_patient, dict(ids, include_staff_actions=True), fail=True)
        assert not work(cover_user) and not work(controller_user)
        held, = work()
        key = held["work_id"]
        assert held["link_state"] == "identity_review" and held["age_seconds"] == 59 and not held["overdue"]
        assert not {"comparison", "current", "proposed"} & held.keys()
        blocked = dict(ids, work_id=key, comparison="held", outcome="applied")
        _post(decide, blocked, fail="stale_revision")
        _post(decide, dict(blocked, outcome="declined", decline_reason="insufficient_evidence"), fail="stale_revision")
        clock.return_value += 1
        frappe.db.set_value("Registry Staff Grant", grant, "active", 0)
        frappe.db.commit()
        with TestCase().assertRaises(RuntimeError):
            site.escalate_due()
        assert not saved(key)["raised"]
        frappe.db.set_value("Registry Staff Grant", grant, "active", 1)
        frappe.db.commit()
        # Both escalation recipients share one journal transaction.
        pending = saved(key)
        write = CorrectionJournal.raise_work
        for stop_after in (1, 2):
            writes = []

            def interrupted_write(journal, identifier, recipient, raised):
                write(journal, identifier, recipient, raised)
                writes.append(recipient)
                if len(writes) == stop_after:
                    raise OSError("Synthetic interruption")

            with patch.object(CorrectionJournal, "raise_work", interrupted_write), TestCase().assertRaises(RuntimeError):
                site.escalate_due()
            assert len(writes) == stop_after and saved(key) == pending
        assert not work(cover_user) and not work(controller_user)
        _scheduled_pass("open_practice.registry.ehr_correction_site.escalate_due")
        assert saved(key) == dict(pending, raised={cover: 1060, controller: 1060})
        for user in (cover_user, controller_user):
            raised, = work(user)
            assert raised["work_id"] == key and raised["overdue"] and "comparison" not in raised
        assert site.escalate_due() == 0 and read()["revision"] == original["revision"]
        assert consumer.receive_review(peer.decide(ticket, "confirm"), access=access)["payload"]["result"] == "received"
        clock.return_value += 3
        ready, = work()
        assert ready["work_id"] == key and ready["age_seconds"] == 63 and ready["overdue"] and ready["can_apply"]
        assert ready["current"]["legal_name"] == original["legal_name"] and ready["proposed"]["legal_name"] == name
        command = dict(blocked, comparison=ready["comparison"])
        _post(decide, dict(command, changes=dict(legal_name=name)), fail="invalid_request")
        prior = _outbound(uid)
        before = audit.verify_practice(practice)
        frappe.db.rollback()
        with patch.object(CorrectionJournal, "resolve_correction", side_effect=RuntimeError):
            _post(decide, command, fail=True)
        assert read()["revision"] == original["revision"] and _outbound(uid) == prior
        assert saved(key)["state"] == "pending"
        assert audit.verify_practice(practice) == before
        frappe.db.rollback()
        # A decision may be durable while independent audit publication is still pending.
        decision_key = uuid4().hex
        with patch.object(audit, "_append_checkpoint", side_effect=OSError) as interrupted:
            _post(decide, command, key=decision_key, fail="outcome_indeterminate")
        interrupted.assert_called_once()
        assert frappe.local.response["http_status_code"] == 503
        with TestCase().assertRaises(audit.AuditUnavailable):
            audit.verify_practice(practice)
        frappe.db.rollback()
        verify_decision(key, "verified_correction")
        frappe.db.rollback()
        queued = saved(key)
        updates = _outbound(uid)
        assert queued["state"] == "applied" and len(updates) == len(prior) + 1
        _post(decide, dict(command, comparison="other"), key=decision_key, fail="idempotency_conflict")
        _post(decide, command, key=decision_key, user=cover_user, fail="stale_revision")
        actor_grant = frappe.db.get_value("Registry Staff Grant", {
            "roster_binding": staff, "office": route.office_id, "capability": "patient.ehr.review",
        }, "name")
        assert actor_grant
        frappe.db.set_value("Registry Staff Grant", actor_grant, "active", 0)
        frappe.db.commit()
        _post(decide, command, key=decision_key, fail="permission_denied")
        frappe.db.set_value("Registry Staff Grant", actor_grant, "active", 1)
        frappe.db.commit()
        assert _post(decide, command, key=decision_key) == dict(outcome="applied")
        assert audit.verify_practice(practice) == before + 4
        assert saved(key) == queued and _outbound(uid) == updates
        events = [json.loads(row["metadata"])["action"] for row in audit._event_rows(practice, after=before)]
        assert events.count("decide_ehr_correction") == 1 and events[-1] == "replay_decide_ehr_correction"
        frappe.db.rollback()
        _post(decide, command, fail="stale_revision")
        assert read()["legal_name"] == name and not work()
        job, = [row[0] for row in _outbound(uid) if row[2] == "pending"]
        assert consumer.deliver(job) == "applied"
        sent = peer.updates[-1]["payload"]
        assert sent["correction_request_id"] == request_id and sent["snapshot"]["legal_name"] == name
        assert sent["provenance"]["reason"] == "correction_request_accepted"
        applied = saved(key)
        assert applied["decider"] == staff and applied["delivery"] == "queued" and applied["audit"]
        assert applied["notice"]["payload"] == dict(request_id=request_id, outcome="applied",
                                                   demographic_version=sent["demographic_version"])
        assert applied["notice"]["correlation_id"] == proposal["message_id"]
        # The peer durably accepts the original notice, then loses its reply.
        def worker():
            return SiteDelivery(**options, owner_roster=staff, max_attempts=3).resolutions

        accept = peer.accept
        mid = applied["resolution"]

        def drop_reply(message):
            assert message == applied["notice"]
            accept(message)
            raise TimeoutError()

        with patch.object(peer, "accept", drop_reply):
            assert worker().drain(limit=1) == ["queued"]
        first, receipt = peer.receipts[mid]
        assert first == applied["notice"] and saved(key)["delivery"] == "queued"
        _notice_query_plan(applied)
        # No further send while a new hold is outstanding.
        ticket = hold("1990-04-11")
        before_hold_retry = audit.verify_practice(practice)
        frappe.db.rollback()
        _post(decide, command, key=decision_key, fail="stale_revision")
        assert audit.verify_practice(practice) == before_hold_retry and saved(key)["delivery"] == "queued"
        frappe.db.rollback()
        with patch.object(peer, "accept", side_effect=AssertionError):
            assert worker().drain(limit=1) == []
            assert worker().deliver(mid) == "skipped"
        assert saved(key)["attempts"] == 1
        assert consumer.receive_review(peer.decide(ticket, "confirm"), access=access)["payload"]["result"] == "received"
        with patch.object(peer, "accept", wraps=accept) as delivered:
            assert worker().drain(limit=1) == ["received"]
            delivered.assert_called_once_with(first)
        assert saved(key)["attempts"] == 2 and saved(key)["delivery"] == "received"
        assert peer.receipts[mid] == (first, receipt)
        assert worker().acknowledge(receipt, access=access) == "received"
        with TestCase().assertRaises(EhrRefusal):
            worker().acknowledge(dict(receipt, correlation_id=str(uuid4())), access=access)
        assert worker().drain(limit=1) == []
        assert submit(proposal) == ack and not work()

        # The first alternate email was set by the earlier publication test.
        conflict = _post(v1.change_patient_fact, dict(ids, expected_revision=read()["revision"],
                         fact_kind="communication_instruction", action="create", effective_on="2026-03-01",
                         values=dict(restrictions=["no_home_mail"], source_ref=uuid4().hex,
                                     alternate_channels=dict(email=dict(address="blocked@example.invalid")))))
        original, prior = read(), _outbound(uid)
        assert prior[-1][2] == "blocked"
        intake = peer.request(uid, dict(birth_date="1990-04-05"), source="intake_submission")
        assert submit(intake)["payload"]["result"] == "received"
        item, = work()
        assert not item["can_apply"]
        decline = dict(ids, work_id=item["work_id"], comparison=item["comparison"], outcome="declined")
        record = _post(v1.read_patient, dict(ids, include_staff_actions=True))
        assert record["ehr_delivery_alerts"][0]["result"] == "blocked"
        _post(decide, dict(decline, outcome="applied"), fail="stale_revision")
        _post(decide, decline, fail="invalid_request")
        count = audit.verify_practice(practice)
        frappe.db.rollback()
        decline_key = uuid4().hex
        decline["decline_reason"] = "source_value_verified"
        assert _post(decide, decline, key=decline_key) == dict(outcome="declined")
        assert audit.verify_practice(practice) == count + 1
        verify_decision(item["work_id"], "source_value_verified")
        assert _post(decide, decline, key=decline_key) == dict(outcome="declined")
        assert audit.verify_practice(practice) == count + 2
        assert read()["revision"] == original["revision"] and _outbound(uid) == prior
        declined = saved(item["work_id"])
        assert declined["notice"]["payload"] == dict(request_id=intake["payload"]["request_id"], outcome="declined",
                                                    decline_reason="source_value_verified")
        assert worker().deliver(declined["resolution"]) == "received"
        assert saved(item["work_id"])["delivery"] == "received"
        assert peer.outcomes[request_id] == "applied" and peer.outcomes[intake["payload"]["request_id"]] == "declined"

        _post(v1.change_patient_fact, dict(ids, expected_revision=read()["revision"],
              fact_kind="communication_instruction", fact_id=conflict["fact"]["fact_id"],
              action="deactivate", effective_on="2026-03-02"))
        repaired, = [job[0] for job in _outbound(uid) if job[2] == "pending"]
        assert consumer.deliver(repaired) == "applied"
        # A third decision loses its reply and must never be retried after revocation.
        another = peer.request(uid, dict(birth_date="1990-04-12"))
        assert submit(another)["payload"]["result"] == "received"
        pending, = work()
        command = dict(ids, work_id=pending["work_id"], comparison=pending["comparison"],
                       outcome="declined", decline_reason="insufficient_evidence")
        assert _post(decide, command) == dict(outcome="declined")
        unconfirmed = saved(pending["work_id"])
        access_check = peer.access
        tickets = []

        def held_during_negotiation(_):
            with patch.object(peer, "access", access_check):
                tickets.append(hold("1990-04-13"))
            raise TimeoutError()

        with patch.object(peer, "access", held_during_negotiation):
            last_try = SiteDelivery(**options, owner_roster=staff, max_attempts=1).resolutions
            assert last_try.deliver(unconfirmed["resolution"]) == "queued"
        assert saved(pending["work_id"])["attempts"] == 0 and not worker().follow_up()
        reply = consumer.receive_review(peer.decide(tickets[0], "confirm"), access=access)
        assert reply["payload"]["result"] == "received"

        def lose_last(message):
            assert message == unconfirmed["notice"]
            accept(message)
            raise TimeoutError()

        with patch.object(peer, "accept", lose_last):
            assert worker().deliver(unconfirmed["resolution"]) == "queued"
        _, delayed = peer.receipts[unconfirmed["resolution"]]
        hold("1990-04-09")
        late = peer.request(uid, dict(birth_date="1990-04-10"))
        assert submit(late)["payload"]["result"] == "received"
        waiting, = work()
        ended = peer._send(uid, "link.review_resolved", dict(review_id=peer.holds[uid]["review"],
                           resolved_by="chart-reviewer", outcome="revoked"))
        assert consumer.receive_review(ended, access=access)["payload"]["result"] == "received"
        clock.return_value += 61
        assert site.escalate_due() == 0 and work() == []
        closed = saved(waiting["work_id"])
        assert closed["state"] == "closed_unapplied" and closed["reason"] == "revoked"
        assert not closed["raised"] and "notice" not in closed
        for decision in (applied, declined):
            final = saved(decision["work_id"])
            assert final["delivery"] == "received" and final["state"] == decision["state"]
            assert final["notice"] == decision["notice"] and final["audit"] == decision["audit"]
        final = saved(unconfirmed["work_id"])
        assert final["delivery"] == "suppressed" and final["state"] == "declined"
        assert final["notice"] == unconfirmed["notice"] and final["attempts"] == 1
        with TestCase().assertRaises(EhrRefusal):
            worker().acknowledge(delayed, access=access)
        assert saved(pending["work_id"])["delivery"] == "suppressed"
        for decision in (applied, declined):
            _, original_ack = peer.receipts[decision["resolution"]]
            assert worker().acknowledge(original_ack, access=access) == "received"
        with patch.object(peer, "accept", side_effect=AssertionError):
            assert worker().drain(limit=3) == [] and worker().deliver(final["resolution"]) == "skipped"
        assert audit.verify_practice(practice) > before
        assert not frappe.db.count("OpenPractice Billing Case") and not frappe.db.count("OpenPractice Claim Batch")
    report("site-eb09-delivery", lost_reply=True, fresh_worker=True, attempts=2, held_retry=True,
           identical=True, replay=True, altered_refused=True, applied_received=True, declined_received=True,
           retry_suppressed_after_revocation=True, receipts_preserved=True, late_refused=True,
           hold_during_access=True, queue_index=True)
    report("site-eb09", received_once=True, no_auto_edit=True, receipt_rollback=True, hold_both=True,
           key_checked=True, audit_rollback=True, decline_audited=True, grant_retry=True, two_staff_reads=True, privacy_block=True, suppressed=True,
           scheduled_raise=True, age_seconds=63, applied=True, edit_rollback=True, audits=3, correlated=True,
           decision_replay=True, retry_anchored=True, escalation_rollback=True,
           declined=True, revoked_unapplied=True, simulated_notices=2, billing_cases=0, claim_batches=0)


def _publication_site(site, options, config, staff, patient, uid, report):
    with site("practice"), patch.dict(frappe.conf, **config):
        for capability in ("patient.update", "patient.lifecycle", "patient.contact.update", "patient.communication.update"):
            frappe.get_doc(dict(doctype="Registry Staff Grant", roster_binding=staff, role="registrar",
                                office=options["route"].office_id, capability=capability, active=1)).insert(
                                    ignore_permissions=True)
        frappe.db.commit()
        key = _rollback_and_edit(options, patient, uid, staff, report)
    with site("practice"), patch.dict(frappe.conf, **config):
        _dispatch_site(options, uid, staff, key, report)
    with site("practice"), patch.dict(frappe.conf, **config):
        _edit_cases(options, patient, uid, staff, report)
    with site("practice"), patch.dict(frappe.conf, **config):
        _held_decisions(options, patient, uid, staff, report)
    with site("practice"), patch.dict(frappe.conf, **config):
        _calendar_site(options, patient, uid, staff, report)
    with site("practice"), patch.dict(frappe.conf, **config), _clock(78):
        _correction_site(options, patient, uid, staff, report)


def _registry(site, trial, key, report):
    from open_practice.registry import audit, ehr_staff

    peer = trial.chart
    peer.patients["OC-STAFF"] = dict(peer.patients["OC-1"], id="OC-STAFF")
    route = peer.route
    options = dict(route=route, peer=peer, key=key)
    with TemporaryDirectory() as directory:
        config = dict(registry_audit_key=token_bytes(32).hex(), registry_audit_anchor_dir=directory,
                      registry_ehr_journal_key=key.hex())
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
        _publication_site(site, options, config, staff, patient, receipt["link_id"], report)


if __name__ == "__main__":
    import ehr_site_qa as bench
    from open_practice import ehr_links

    bench.opt_in()
    os.chdir(bench.SITES)
    bench.bootstrap()
    schema_path = Path(ehr_links.__file__).parent / "ehr_contracts/openpractice-ehr-patient-link-1.0.schema.json"
    exercise(bench.site, schema_path, lambda phase, **counts: print(phase, counts))
