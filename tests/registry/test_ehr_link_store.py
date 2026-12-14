"""Portable link journal tests. site_ehr_link also exercises native MariaDB locks."""

from dataclasses import replace
import os
from pathlib import Path
from secrets import token_bytes
import sqlite3
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase, skipUnless
from unittest.mock import patch
from uuid import uuid4

from open_practice.ehr_contract import EhrRefusal
from open_practice.ehr_store import _EXTRA
from open_practice.registry.ehr_link import DIGEST, RevisionRejected
from open_practice.registry.ehr_link_store import SiteLinkJournal
from open_practice.registry.transport import ApiFault
from ehr_link_fixture import ChartDouble, LinkTrial


class Cursor(sqlite3.Cursor):
    def execute(self, sql, values=()):
        if sql.startswith("SET TRANSACTION"):
            return self
        sql = sql.replace("START TRANSACTION", "BEGIN IMMEDIATE").replace(" FOR UPDATE", "")
        sql = sql.replace("ON DUPLICATE KEY UPDATE pair=pair", "ON CONFLICT(pair) DO NOTHING")
        return super().execute(sql.replace("%s", "?"), values)


class Database(sqlite3.Connection):
    def cursor(self):
        return super().cursor(Cursor)


@skipUnless(os.getenv("RATIFIED_PATIENT_LINK_SCHEMA"), "requires the ratified patient-link schema")
class NativeJournalTests(TestCase):
    def setUp(self):
        folder = Path(self.enterContext(TemporaryDirectory()))
        self.trial = LinkTrial(folder, os.environ["RATIFIED_PATIENT_LINK_SCHEMA"])
        self.trial.close()
        self.path = folder / "practice.sqlite"
        db = sqlite3.connect(self.path)
        self.addCleanup(db.close)
        self.db = db
        for name in ("patient_link_guard", "patient_link", "revoked"):
            ddl = _EXTRA[name].replace("BIGINT AUTO_INCREMENT", "INTEGER").replace(",\n        KEY(pair,patient_key,seq)", "")
            db.execute(f"CREATE TABLE ehr_{name} ({ddl})")
        self.peer = self.trial.chart
        self.route = self.peer.route
        self.key = token_bytes(32)
        self.cfg = dict(role="practice", tenant="synthetic", local_site="practice.example", peer_site="chart.example",
                        practice=self.route.practice_issuer, chart=self.route.ehr_issuer, patient_link_pin=DIGEST,
                        operators={}, integration_user="integration", link_key=token_bytes(32).hex(),
                        transport_key=token_bytes(32).hex())
        self.site = SimpleNamespace(conf={"ehr_exchange": self.cfg}, local=SimpleNamespace(site="practice.example"),
                                    db=SimpleNamespace(get_connection=lambda: Database(self.path)))
        self.enterContext(patch.dict(sys.modules, frappe=self.site))
        self.open_site()

    def open_site(self):
        self.trial.links = SiteLinkJournal(self.route, key=self.key)
        self.journal = self.trial.links
        self.service = self.trial.service()

    def compare(self, patient="patient-1"):
        ticket = self.service.preview(dict(mode="link_existing", patient_id=patient, ehr_patient_id="OC-1"))
        return dict(comparison=ticket["comparison"], confirmed=True)

    def test_reopen_recovers_the_original_request_and_sealed_receipt(self):
        approval = self.compare()
        exchange = self.peer.exchange

        def lost(request, **options):
            self.assertEqual(SiteLinkJournal(self.route, key=self.key).entry(request["link_id"])["state"], "pending")
            exchange(request, **options)
            raise TimeoutError()

        with patch.object(self.peer, "exchange", lost), self.assertRaises(TimeoutError):
            self.service.confirm(approval)
        self.open_site()
        self.assertIsNone(self.journal.receipt(self.peer.requests[0]["link_id"]))
        confirmed = self.compare()
        result = self.service.confirm(confirmed)
        self.open_site()
        self.assertEqual(self.service.confirm(confirmed), result)
        request, = self.peer.requests
        row = self.journal.entry(result["link_id"])
        self.assertEqual(row["message_id"], request["message_id"])
        self.assertEqual(row["actor"], self.trial.grant.roster_id)
        self.assertEqual(row["target"], request["subject"]["ehr_patient"])
        self.assertNotIn("snapshot", row)
        for field in ("Synthetic-Ana", "1990-04-07", "patient-1", "OC-1", "registrar-1"):
            self.assertNotIn(field, str(self.db.execute("SELECT * FROM ehr_patient_link").fetchall()))

    def test_wrong_site_key_office_and_practice_cannot_read_or_restart(self):
        uid = self.service.confirm(self.compare())["link_id"]
        for route, key in [(self.route, token_bytes(32)), (replace(self.route, practice_id="p2"), self.key),
                           (replace(self.route, office_id="o2"), self.key)]:
            journal = SiteLinkJournal(route, key=key)
            with self.assertRaises(EhrRefusal):
                journal.receipt(uid)
            with self.assertRaises(EhrRefusal):
                journal.latest_attempt(route, "patient-1")
        self.cfg["tenant"] = "other"
        with self.assertRaises(EhrRefusal):
            self.journal.receipt(uid)

    def test_no_approval_no_writes_and_no_dispatch(self):
        with self.assertRaises(ApiFault):
            self.service.confirm(dict(self.compare(), confirmed=False))
        self.assertFalse(self.peer.requests)
        for table in ("ehr_patient_link_guard", "ehr_patient_link"):
            self.assertFalse(self.db.execute(f"SELECT * FROM {table}").fetchall())

    def test_pre_write_refusal_retires_only_the_rejected_attempt(self):
        def stale(message, **options):
            raise RevisionRejected(message["link_id"], message["message_id"])

        with patch.object(self.peer, "exchange", stale), self.assertRaises(RevisionRejected):
            self.service.confirm(self.compare())
        self.open_site()
        self.assertEqual(self.service.confirm(self.compare())["status"], "active")
        rows = self.db.execute("SELECT state FROM ehr_patient_link ORDER BY seq").fetchall()
        self.assertEqual(rows, [("revision_rejected",), ("active",)])

    def test_result_write_rollback_leaves_approval_replayable(self):
        confirm = self.compare()
        finish = self.journal._finish

        def stop(*args):
            finish(*args)
            raise RuntimeError()

        with patch.object(self.journal, "_finish", stop), self.assertRaises(RuntimeError):
            self.service.confirm(confirm)
        self.open_site()
        sent, = self.peer.requests
        self.assertEqual(self.journal.entry(sent["link_id"])["state"], "pending")
        self.assertEqual(self.service.confirm(confirm)["status"], "active")
        self.assertEqual(len(self.peer.requests), 1)

    def test_active_target_conflict_keeps_each_patient_and_one_resolver(self):
        original = self.service.confirm(self.compare())
        self.trial.patients["p2"] = dict(self.trial.patients["patient-1"], patient_id="p2")
        # An independent reply reports success for a target already active here.
        self.service = self.trial.service(ChartDouble(self.route.ehr_issuer, self.trial.schema))
        other = self.service.confirm(self.compare("p2"))
        self.assertEqual(other["status"], "identity_review")
        row = self.journal.entry(other["link_id"])
        self.assertEqual((row["resolver"], row["reason"]), ("openpractice", "second_active_link_same_issuer"))
        self.assertTrue(row["review_id"])
        self.assertEqual(self.journal.receipt(original["link_id"]), original)

    def test_peer_identity_review_is_preserved(self):
        self.peer.patients["OC-1"]["birth_date"] = None
        result = self.service.confirm(self.compare())
        row = self.journal.entry(result["link_id"])
        self.assertEqual((row["state"], row["resolver"]), ("identity_review", "ehr"))
        self.assertEqual(row["review_id"], next(iter(self.peer.replies.values()))[1]["payload"]["review_id"])

    def test_revocation_wins_over_cached_success(self):
        confirm = self.compare()
        uid = self.service.confirm(confirm)["link_id"]
        self.db.execute("INSERT INTO ehr_revoked VALUES (?,?,?)", (self.journal.channel, uid, 1))
        self.db.commit()
        self.assertEqual(self.service.confirm(confirm), {"link_id": uid, "status": "revoked"})
        self.assertEqual(len(self.peer.requests), 1)

    def test_tampered_receipt_cannot_authorize_a_retry(self):
        result = self.service.confirm(self.compare())
        self.db.execute("UPDATE ehr_patient_link SET request_id=?", (str(uuid4()),))
        self.db.commit()
        with self.assertRaises(EhrRefusal):
            self.journal.receipt(result["link_id"])

    def test_reused_reply_id_cannot_resolve_another_request(self):
        first = self.service.confirm(self.compare())
        used = self.journal.entry(first["link_id"])["result_id"]
        exchange = self.peer.exchange

        def replay(*args, **options):
            return dict(exchange(*args, **options), message_id=used.upper())

        with patch.object(self.peer, "exchange", replay), self.assertRaises(EhrRefusal):
            self.service.confirm(self.compare())
        self.assertEqual(self.journal.receipt(first["link_id"]), first)
        self.assertIsNone(self.journal.receipt(self.peer.requests[-1]["link_id"]))

    def revoke(self, uid):
        self.db.execute("INSERT INTO ehr_revoked VALUES (?,?,?)", (self.journal.channel, uid, 1))
        self.db.commit()

    def test_fresh_journal_in_another_tenant_cannot_recover_the_old_receipt(self):
        uid = self.service.confirm(self.compare())["link_id"]
        self.revoke(uid)
        self.cfg["tenant"] = "another"
        self.open_site()
        with self.assertRaises(EhrRefusal):
            self.journal.receipt(uid)
        with self.assertRaises(EhrRefusal):
            self.journal.entry(uid)

    def test_revoked_pending_approval_cannot_dispatch_again(self):
        confirmation = self.compare()
        with patch.object(self.peer, "exchange", side_effect=TimeoutError()), self.assertRaises(TimeoutError):
            self.service.confirm(confirmation)
        uid = self.journal.latest_attempt(self.route, "patient-1")["link_id"]
        self.revoke(uid)
        with patch.object(self.peer, "exchange") as exchange:
            self.assertEqual(self.service.confirm(confirmation), dict(link_id=uid, status="revoked"))
            exchange.assert_not_called()

    def test_relink_after_revocation_keeps_prior_evidence(self):
        uid = self.service.confirm(self.compare())["link_id"]
        self.revoke(uid)
        self.service = self.trial.service(ChartDouble(self.route.ehr_issuer, self.trial.schema))
        replacement = self.service.confirm(self.compare())
        self.assertEqual(replacement["status"], "active")
        self.assertNotEqual(replacement["link_id"], uid)
        self.assertEqual(self.journal.receipt(uid)["status"], "revoked")
        self.assertEqual(self.journal.entry(uid)["actor"], self.trial.grant.roster_id)

    def test_partial_restore_cannot_issue_a_second_request(self):
        confirmation = self.compare()
        with patch.object(self.peer, "exchange", side_effect=TimeoutError()), self.assertRaises(TimeoutError):
            self.service.confirm(confirmation)
        self.db.execute("DELETE FROM ehr_patient_link_guard")
        self.db.commit()
        self.key = token_bytes(32)
        self.open_site()
        with self.assertRaises(EhrRefusal):
            self.compare()
        with self.assertRaises(EhrRefusal):
            self.service.confirm(confirmation)
        self.assertFalse(self.peer.requests)

    def test_reply_must_use_a_distinct_uuid(self):
        exchange = self.peer.exchange

        def reflected(message, **options):
            return dict(exchange(message, **options), message_id=message["message_id"].upper())

        with patch.object(self.peer, "exchange", reflected), self.assertRaises(EhrRefusal):
            self.service.confirm(self.compare())
        self.assertTrue(self.journal.latest_attempt(self.route, "patient-1")["pending"])

    def test_remote_read_failure_takes_no_extra_database_connection(self):
        approval = self.compare()
        with patch.object(self.site.db, "get_connection") as connect:
            with patch.object(self.peer, "demographics", side_effect=TimeoutError()), self.assertRaises(TimeoutError):
                self.service.confirm(approval)
            connect.assert_not_called()

    def test_incomplete_active_slots_and_altered_result_index_are_rejected(self):
        uid = self.service.confirm(self.compare())["link_id"]
        with self.assertRaises(sqlite3.IntegrityError):
            self.db.execute("UPDATE ehr_patient_link SET active_target=NULL")
        self.db.rollback()
        self.db.execute("UPDATE ehr_patient_link SET result_key=?", ("0" * 64,))
        self.db.commit()
        with self.assertRaises(EhrRefusal):
            self.journal.receipt(uid)

    def test_office_cannot_reuse_the_same_key_on_another_site(self):
        uid = self.service.confirm(self.compare())["link_id"]
        self.site.local.site = self.cfg["local_site"] = "other.example"
        self.open_site()
        with self.assertRaises(EhrRefusal):
            self.journal.entry(uid)
        with self.assertRaises(EhrRefusal):
            self.compare()
