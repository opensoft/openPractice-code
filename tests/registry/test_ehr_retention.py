"""EB-15. Keep replay exact until both custodians end retry and redrive."""
from base64 import b64encode
from contextlib import closing
from importlib.util import find_spec, module_from_spec
from pathlib import Path
import secrets
import sqlite3
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch
from uuid import uuid4

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from open_practice.clinical_facts import Receiver
from open_practice.ehr_admission import pair_id
from open_practice.ehr_wire import Channel, CONTRACT, PINS, RETRACT, Refused, encode


def authorities(tenant, practice, chart):
    keys = {role: Ed25519PrivateKey.generate() for role in ("chart", "practice")}
    approvers = {role: b64encode(k.public_key().public_bytes_raw()).decode() for role, k in keys.items()}
    return keys, dict(tenant=tenant, practice=practice, chart=chart,
                      transport_key=secrets.token_hex(32), approvers=approvers)


def sign(keys, cfg, ledger, event, content, accepted, disposition="accepted_retry_and_redrive_closed"):
    data = dict(pair=pair_id(cfg), ledger=ledger, event=event, content=content,
                accepted=accepted, disposition=disposition)
    body = b"ehr-withdrawal-retirement-v1\0" + encode(data)
    return {role: b64encode(key.sign(body)).decode() for role, key in keys.items()}


class WithdrawalRetentionTests(TestCase):
    def setUp(self):
        self.keys, self.cfg = authorities("SYN", "openpractice-test", "openchart-test")
        self.cfg.update(role="practice", local_site="p", peer_site="c", integration_user="service",
                        operators={"custodian": "SYN-O"}, operator_role="operator")
        self.session = SimpleNamespace(user="custodian")
        self.path = Path(self.enterContext(TemporaryDirectory())) / "ledger.sqlite"
        self.access = "active"
        self.peer = Channel("SYN", "openchart-test", "openpractice-test", str(uuid4()), "SYN-P", "SYN-S",
                            bytes.fromhex(self.cfg["transport_key"]), lambda: self.access, "2.0", PINS["2.0"])
        self.event = str(uuid4())
        self.message = dict(contract=CONTRACT, contract_version="2.0", message_id=self.event,
                            issued_at="2026-01-01T12:00:00Z", issuer=self.peer.chart, link_id=self.peer.link,
                            subject=self.peer.subject, message_type=RETRACT,
                            payload=dict(resource_refs=[dict(resource_type="Condition", id="SYN", version=1)],
                                         retraction_reason="unmapped_reason"))
        self.review = Mock()
        self.original = self.deliver()
        self.review.assert_called_once()
        self.db = self.enterContext(closing(sqlite3.connect(self.path)))
        self.db.execute("CREATE TABLE ehr_audit(revision PRIMARY KEY,pair,phase,recorded,proof)")
        self.content, self.accepted = self.db.execute("SELECT content,accepted FROM receipts").fetchone()
        self.proof = self.sign()
        self.sql_db = SimpleNamespace(sql=self.sql)
        site = SimpleNamespace(db=self.sql_db, session=self.session, local=SimpleNamespace(site="p"),
                               conf={"ehr_exchange": self.cfg}, get_roles=lambda _: ["operator"],
                               whitelist=lambda **kw: lambda fn: fn)
        self.enterContext(patch.dict("sys.modules", {"frappe": site}))
        spec = find_spec("open_practice.ehr_site")
        self.api = module_from_spec(spec)
        spec.loader.exec_module(self.api)
        self.gate = Mock(record={"entries": {}, "closed": {}})
        self.api.locked = Mock(return_value=self.gate)

    def sign(self, ledger="site", disposition="accepted_retry_and_redrive_closed"):
        return sign(self.keys, self.cfg, ledger, self.event, self.content, self.accepted, disposition)

    def sql(self, query, args):
        query = query.replace("ehr_receipts", "receipts").replace(" FOR UPDATE", "").replace("%s", "?")
        self.sql_db._cursor = self.db.execute(query, args)
        return self.sql_db._cursor.fetchall()

    def deliver(self):
        result = Receiver(self.peer, self.path).receive(self.peer.pack("notify", self.message),
                                                       on_withdrawal=self.review)
        return self.peer.unpack("receipt/" + self.event, result)

    def retire(self, proof):
        with self.db:
            self.api.retire_withdrawal(self.event, proof)

    def test_open_delivery_or_wrong_proof_keeps_exact_reply(self):
        self.session.user = "service"
        with self.assertRaises(Refused):
            self.retire(self.proof)
        self.api.locked.assert_not_called()
        self.session.user = "custodian"
        self.gate.record["entries"][self.event] = {}
        with self.assertRaisesRegex(Refused, "retry_open"):
            self.retire(self.proof)
        self.gate.record["entries"].clear()
        wrong = sign(self.keys, self.cfg, "site", self.event, "0" * 64, self.accepted)
        for bad in (None, {}, wrong, self.sign("registry"), self.sign(disposition="held"),
                    dict(self.proof, chart=self.proof["practice"])):
            with self.assertRaisesRegex(Refused, "approval_invalid"):
                self.retire(bad)
        self.assertEqual(self.original, self.deliver())
        self.assertEqual(self.db.execute("SELECT count(*) FROM ehr_audit").fetchone(), (0,))

    def test_bad_identifier_and_signed_incomplete_receipts_are_refused(self):
        for bad in (None, [], "no-id", "f" * 32):
            with self.assertRaisesRegex(Refused, "^invalid_event$"):
                self.api.retire_withdrawal(bad, {})
        self.api.locked.assert_not_called()
        for content, stamp in ((None, self.accepted), ("z" * 64, self.accepted),
                               (self.content, None), (self.content, "2026-12-13T00:00:00"),
                               (self.content, "2026-12-13T00:00:00+01:00")):
            proof = sign(self.keys, self.cfg, "site", self.event, content, stamp)
            with self.assertRaisesRegex(Refused, "^invalid_receipt$"), self.db:
                self.db.execute("UPDATE receipts SET content=?,accepted=?", (content, stamp))
                self.api.retire_withdrawal(self.event, proof)
        self.assertEqual(self.deliver(), self.original)
        self.assertEqual(self.db.execute("SELECT count(*) FROM ehr_audit").fetchone(), (0,))

    def test_approval_change_aborts_receipt_and_audit_together(self):
        self.gate.current.side_effect = Refused("stale_checkpoint")
        with self.assertRaisesRegex(Refused, "stale_checkpoint"):
            self.retire(self.proof)
        self.assertEqual(self.deliver(), self.original)
        self.assertEqual(self.db.execute("SELECT count(*) FROM ehr_audit").fetchone(), (0,))

    def test_retired_equivalent_replay_and_conflict_preserve_every_effect(self):
        self.assertEqual(self.original["action"], "review_withdrawal")
        self.assertEqual(self.deliver(), self.original)
        guards = self.db.execute("SELECT * FROM unresolved_withdrawals").fetchall()
        self.assertEqual(len(guards), 1)
        self.retire(self.proof)
        self.retire(self.proof)
        self.assertEqual(self.db.execute("SELECT * FROM unresolved_withdrawals").fetchall(), guards)
        before = list(self.db.iterdump())
        self.message["message_id"] = self.event.upper()
        self.message["payload"].pop("retraction_reason")
        self.assertEqual(self.deliver(), {"action": "outcome_retired"})
        self.access = "paused"
        with self.assertRaisesRegex(Refused, "not_authorized"):
            self.deliver()
        self.access = "active"
        self.message["payload"]["resource_refs"][0]["version"] = 2
        with self.assertRaisesRegex(Refused, "event_conflict"):
            self.deliver()
        self.review.assert_called_once()
        self.assertEqual(before, list(self.db.iterdump()))
        self.assertNotIn("unmapped_reason", "\n".join(before))
        self.assertEqual(self.db.execute("SELECT total FROM reason_counts").fetchall(), [(1,)])
        self.assertEqual(self.db.execute("SELECT count(*) FROM ehr_audit").fetchone(), (1,))
        self.assertEqual(self.db.execute("SELECT content,accepted FROM receipts").fetchall(),
                         [(self.content, self.accepted)])
