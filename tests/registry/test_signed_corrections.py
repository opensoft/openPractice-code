"""Signed corrections bind a verified predecessor to its own submitted case only."""

from contextlib import closing
from dataclasses import replace
from pathlib import Path
from secrets import token_bytes
import sqlite3
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from uuid import uuid4

from open_practice.claim_corrections import correction_work, requested_cases
from open_practice.claim_follow_up import Submission
from open_practice.clinical_facts import Receiver
from open_practice.ehr_history import fingerprint
from open_practice.ehr_wire import Channel, CONTRACT, CORRECT, PINS, RETRACT, identity, pointer
from open_practice.mock_openchart import read_mock_response
from open_practice.registry.context import RegistryAccessDenied, RegistryActor


ENC = "OC-MOCK-000001"


class SignedCorrectionTests(TestCase):
    def setUp(self):
        self.path = Path(self.enterContext(TemporaryDirectory())) / "ledger.sqlite"
        self.peer = Channel("SYN", "openchart-test", "openpractice-test", str(uuid4()), "SYN-P", "SYN-S",
                            token_bytes(32), lambda: "active", "2.0", PINS["2.0"])
        self.payload = read_mock_response(ENC)["payload"]
        self.old = pointer("Condition", self.payload["conditions"][0])
        self.new = dict(self.old, version=2)
        self.notice = self.message(CORRECT, dict(resource_refs=[self.new], supersedes=[self.old]))
        self.event = self.notice["message_id"]
        self.case = SimpleNamespace(name="CASE-A", chart_revision=self.read().revision)
        self.receipt = Submission.recorded("Batch-A", "a" * 64, "snapshot", "upload")
        self.user = "assigned"
        self.actor = RegistryActor("roster", "party", "biller", "practice", "office")

    def message(self, kind, payload):
        return dict(contract=CONTRACT, contract_version="2.0", message_id=str(uuid4()),
                    issued_at="2026-12-01T12:00:00Z", issuer=self.peer.chart, link_id=self.peer.link,
                    subject=self.peer.subject, message_type=kind, payload=payload)

    def read(self):
        def exchange(request):
            nonce = self.peer.unpack("read", request)["nonce"]
            return self.peer.pack("response/" + nonce, self.message("facts.result", self.payload))
        return Receiver(self.peer, self.path).read(exchange, ENC)

    def send(self, notice=None):
        message = notice or self.notice
        reply = Receiver(self.peer, self.path).receive(self.peer.pack("notify", message))
        return self.peer.unpack("receipt/" + message["message_id"], reply)

    def sql(self, query, args=()):
        with closing(sqlite3.connect(self.path)) as db, db:
            return db.execute(query, args).fetchall()

    def work(self, **kwargs):
        with closing(sqlite3.connect(self.path)) as db, db:
            return correction_work(db, self.peer, self.case, self.receipt, self.user, self.actor, **kwargs)

    def test_dated_exact_pointer_receipt_survives_restart_and_replay(self):
        self.assertIsNone(self.work())
        reply = self.send()
        self.assertEqual(reply, {"action": "read_corrected_facts", "count": 1})
        row, = self.sql("""SELECT t.scope,t.ref,t.successor,r.issuer,r.event,r.accepted
                            FROM correction_targets t JOIN receipts r
                            ON t.issuer=r.issuer AND t.event=r.event AND t.digest=r.content""")
        self.assertEqual(row[:5], (self.peer.scope, fingerprint(identity(self.old)), fingerprint(identity(self.new)),
                                   fingerprint([self.peer.tenant, self.peer.chart]), self.event))
        self.assertTrue(row[5].endswith("+00:00"))
        first = self.work()
        self.assertEqual(first["actions"], ["correct"])
        self.assertEqual(self.send(), reply)
        self.assertEqual(self.work(), first)
        self.assertEqual(self.sql("SELECT count(*) FROM correction_targets"), [(1,)])
        self.assertEqual(self.sql("SELECT count(*) FROM correction_requests"), [(0,)])
        self.sql("UPDATE receipts SET content='wrong'")
        self.assertIsNone(self.work())

    def test_unconfirmed_delivery_has_no_staff_effect(self):
        newer = dict(self.new, version=3)
        packet = self.message(CORRECT, dict(resource_refs=[newer], supersedes=[self.new]))
        self.assertTrue(self.send(packet)["retry"])
        self.assertEqual(self.sql("SELECT count(*) FROM correction_targets"), [(0,)])
        self.assertIsNone(self.work())

    def test_failure_after_receipt_rolls_back_hold_and_index(self):
        self.sql("""CREATE TRIGGER stop_index BEFORE INSERT ON correction_targets
                    BEGIN SELECT RAISE(ABORT,'test failure'); END""")
        with self.assertRaises(sqlite3.IntegrityError):
            self.send()
        self.assertEqual(self.sql("SELECT count(*) FROM receipts"), [(0,)])
        self.assertEqual(self.sql("SELECT count(*) FROM correction_targets"), [(0,)])
        self.assertTrue(Receiver(self.peer, self.path).eligible(self.old))
        self.sql("DROP TRIGGER stop_index")
        self.send()
        self.assertFalse(Receiver(self.peer, self.path).eligible(self.old))
        self.assertEqual(self.work()["actions"], ["correct"])

    def test_unrelated_revision_scope_and_claim_cannot_reuse_request(self):
        self.send()
        key = self.work()["id"]
        with self.assertRaises(RegistryAccessDenied):
            self.work(work_id=key, action="void")
        self.case.name = "CASE-B"
        with self.assertRaises(RegistryAccessDenied):
            self.work(work_id=key, action="correct")
        self.case.chart_revision = "unrelated"
        self.assertIsNone(self.work())
        self.case.chart_revision = self.sql("SELECT revision FROM evidence LIMIT 1")[0][0]
        self.peer = replace(self.peer, link=str(uuid4()))
        self.assertIsNone(self.work())

    def test_withdrawal_after_display_invalidates_correction_only_choice(self):
        self.send()
        key = self.work()["id"]
        self.send(self.message(RETRACT, dict(resource_refs=[self.old], retraction_reason="withdrawn")))
        with self.assertRaises(RegistryAccessDenied):
            self.work(work_id=key, action="correct")
        self.assertEqual(self.sql("SELECT count(*) FROM correction_requests"), [(0,)])

    def test_exact_retry_preserves_original_decision_and_upload(self):
        self.send()
        item = self.work()
        request = dict(work_id=item["id"], action="correct")
        saved = self.work(**request)
        self.assertEqual(saved["decision"], "correct")
        self.assertEqual(saved["actions"], [])
        self.assertEqual(self.work(**request), saved)
        self.assertEqual(self.sql("SELECT count(*) FROM correction_requests"), [(1,)])
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(requested_cases(db, self.receipt, self.user), {fingerprint(self.case.name)})
            self.assertEqual(requested_cases(db, self.receipt, "other"), set())
        self.receipt = replace(self.receipt, evidence="changed")
        with self.assertRaises(RegistryAccessDenied):
            self.work(**request)
