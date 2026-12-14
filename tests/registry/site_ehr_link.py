"""Run before provisioning on fresh sites as in deploy/practicelab/clinical-facts.md.

From this checkout in the disposable bench, with QA_EHR_DISPOSABLE=1, run
PYTHONPATH=deploy/practicelab <bench-python> tests/registry/site_ehr_link.py
instead of the ordinary clinical exchange test. Both sites must be unbound.

This exercises the installed practice app with real independent MariaDB
connections. The staff grant, registry projection and responding peer are
synthetic. No patient link is added to clinical admission or billing.
"""

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import replace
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


if __name__ == "__main__":
    import ehr_site_qa as bench
    from open_practice import ehr_links

    bench.opt_in()
    os.chdir(bench.SITES)
    bench.bootstrap()
    schema_path = Path(ehr_links.__file__).parent / "ehr_contracts/openpractice-ehr-patient-link-1.0.schema.json"
    exercise(bench.site, schema_path, lambda phase, **counts: print(phase, counts))
