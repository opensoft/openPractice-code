"""EB-03/05/12. Signed patient-link receipts, synthetic Frappe sites and a real local journal."""

from base64 import b64encode
from copy import deepcopy
from importlib.util import find_spec, module_from_spec
import json
import secrets
import sqlite3
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch
from uuid import uuid4

from cryptography.fernet import Fernet

from open_practice.ehr_admission import pair_id
from open_practice.ehr_transport import decode_wire
from open_practice.ehr_wire import Refused, encode


LOG = "open_practice.ehr_contract"
PRIVATE = "Synthetic non-contract note"


class RevocationTests(TestCase):
    def setUp(self):
        self.uid = str(uuid4())
        self.mid = str(uuid4())
        self.cfg = {
            "role": "practice", "tenant": "SYN", "chart": "chart", "practice": "practice",
            "local_site": "practice.localhost", "peer_site": "chart.localhost",
            "operators": {"staff": "SYN-OPERATOR"}, "operator_role": "staff", "link_operators": ["staff"],
            "integration_user": "peer", "transport_key": secrets.token_hex(32), "link_key": secrets.token_hex(32),
            "links": {self.uid: {"patient": "SYN-P", "subscriber": "SYN-S", "billing_access": "active"}},
        }
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.db.executescript("""
            CREATE TABLE ehr_control (pair TEXT PRIMARY KEY);
            CREATE TABLE ehr_revoked (pair TEXT,uid TEXT,effective_end INTEGER,PRIMARY KEY(pair,uid));
            CREATE TABLE ehr_links (issuer TEXT,event TEXT,uid TEXT,digest TEXT,body TEXT,
                state TEXT,due INTEGER,PRIMARY KEY(issuer,event));
        """)
        self.db.execute("INSERT INTO ehr_control VALUES (?)", (pair_id(self.cfg),))
        self.db.commit()
        self.session = SimpleNamespace(user="peer")
        self.local = SimpleNamespace(site=self.cfg["local_site"], response=SimpleNamespace())
        site = SimpleNamespace(
            conf={"ehr_exchange": self.cfg}, local=self.local, session=self.session,
            get_roles=lambda _: ["staff"], whitelist=lambda **_: lambda f: f,
            db=SimpleNamespace(sql=self.sql, commit=self.db.commit, rollback=self.db.rollback),
        )
        box = Fernet(Fernet.generate_key())
        password = SimpleNamespace(encrypt=lambda s: box.encrypt(s.encode()).decode(),
                                   decrypt=lambda s: box.decrypt(s.encode()).decode())
        self.enterContext(patch.dict("sys.modules", {"frappe": site, "frappe.utils.password": password}))
        spec = find_spec("open_practice.ehr_links")
        self.api = module_from_spec(spec)
        spec.loader.exec_module(self.api)
        self.cfg["patient_link_pin"] = self.api.PIN

    def sql(self, statement, args=()):
        query = statement.replace(" FOR UPDATE", "").replace("INSERT IGNORE", "INSERT OR IGNORE")
        return self.db.execute(query.replace("%s", "?"), args).fetchall()

    def notice(self):
        msg = self.api._message(self.cfg, self.uid, "link.revoked",
                                {"reason": "peer_request", "revoked_by": "SYN-CHART"}, self.mid)
        return dict(msg, issuer="chart")

    def signed(self, msg):
        # Use a valid tag even when the full message would fail the sending validator.
        body = encode(msg)
        return self.api._tag(self.cfg, self.uid, body) + b"\n" + body

    def receive(self, packet):
        result = self.api.receive(self.uid, "1.0", b64encode(packet).decode())
        raw = decode_wire(result)
        ack = json.loads(raw.partition(b"\n")[2])
        self.assertEqual(raw, self.api._pack(self.cfg, self.uid, ack))
        self.assertEqual(ack["issuer"], "practice")
        self.assertEqual(ack["link_id"], self.uid)
        self.assertEqual(ack["message_type"], "message.ack")
        self.assertEqual(self.local.response.headers, {"Cache-Control": "no-store"})
        return ack

    def test_signed_bad_payload_gets_only_a_coded_receipt_then_corrected_retry_applies_once(self):
        self.mid = "ABCD1234-CAFE-4F00-8D00-A123456789EF"
        msg = self.notice()
        bad = deepcopy(msg)
        bad["payload"]["extra"] = PRIVATE
        before = self.db.total_changes
        with self.assertLogs(LOG, level="WARNING") as logs:
            ack = self.receive(self.signed(bad))
        record, = logs.records
        self.assertEqual(json.loads(record.getMessage()), {
            "message_id": self.mid, "link_id": self.uid, "reject_reason": "schema_invalid",
        })
        self.assertIsNone(record.exc_info)
        self.assertEqual(ack["payload"], {
            "acked_message_id": self.mid, "result": "rejected", "reject_reason": "schema_invalid",
        })
        self.assertEqual(ack["correlation_id"], self.mid)
        self.assertNotEqual(ack["message_id"].lower(), self.mid.lower())
        self.assertNotIn(PRIVATE, str((vars(record), ack)))
        self.assertEqual(self.db.total_changes, before)
        good = self.signed(msg)
        accepted = self.receive(good)
        self.assertEqual(accepted["payload"], {"acked_message_id": self.mid, "result": "received"})
        self.assertEqual(accepted["correlation_id"], self.mid)
        self.assertNotEqual(accepted["message_id"].lower(), self.mid.lower())
        self.assertEqual(self.receive(good), accepted)
        self.assertEqual(self.sql("SELECT state FROM ehr_links"), [("received",)])
        self.assertEqual(self.sql("SELECT uid FROM ehr_revoked"), [(self.uid,)])

    def test_untrusted_packet_or_route_never_elicits_a_receipt(self):
        msg = self.notice()
        msg["payload"]["extra"] = PRIVATE
        packet = self.signed(msg)
        packets = [packet[65:], b"0" * 64 + packet[64:]]
        for field, value in (("issuer", "unknown"), ("link_id", str(uuid4())), ("message_id", PRIVATE),
                             ("message_id", []), ("contract", "unknown"), ("contract_version", "1.1"),
                             ("subject", {}), ("message_type", "message.ack"), ("issued_at", "invalid")):
            packets.append(self.signed({**msg, field: value}))
        before = self.db.total_changes
        with self.assertNoLogs(LOG):
            for i, item in enumerate(packets):
                with self.subTest(packet=i), self.assertRaises(Refused):
                    self.receive(item)
        self.assertEqual(self.db.total_changes, before)

    def queue(self):
        self.session.user = "staff"
        self.api.revoke(self.uid, self.mid, "peer_request")
        self.db.commit()
        self.session.user = "peer"
        return self.sql("SELECT body FROM ehr_links")[0][0]

    def reply(self, result="received", **kw):
        msg = self.api._message(self.cfg, self.uid, "message.ack",
                                {"acked_message_id": self.mid, "result": result, **kw}, str(uuid4()))
        return dict(msg, issuer="chart")

    def test_rejection_is_recorded_once_and_does_not_undo_local_revocation(self):
        original = self.queue()
        reply = self.reply("rejected", reject_reason="schema_invalid")
        reply["correlation_id"] = self.mid
        with patch.object(self.api, "exchange", return_value=self.signed(reply)) as exchange:
            with self.assertLogs(LOG, level="WARNING") as logs:
                self.assertEqual(self.api.dispatch(), 0)
            self.sql("UPDATE ehr_links SET due=0")
            self.assertEqual(self.api.dispatch(), 0)
            exchange.assert_called_once()
        record, = logs.records
        self.assertEqual(json.loads(record.getMessage()), {
            "message_id": self.mid, "link_id": self.uid, "reject_reason": "schema_invalid",
        })
        self.assertEqual(self.sql("SELECT uid FROM ehr_revoked"), [(self.uid,)])
        state, sealed = self.sql("SELECT state,body FROM ehr_links")[0]
        self.assertEqual(state, "rejected")
        self.assertNotIn("peer_request", sealed)
        self.assertEqual(json.loads(self.api.decrypt(sealed)), {
            "message": json.loads(self.api.decrypt(original)), "reject_reason": "schema_invalid",
            "ack_id": reply["message_id"],
        })

    def test_bad_receipts_stay_queued_and_previous_sender_can_acknowledge(self):
        original = self.queue()
        for i, msg in enumerate((
            dict(self.reply(), correlation_id=str(uuid4())), dict(self.reply(), message_id=self.mid),
            dict(self.reply(), issuer="other"), dict(self.reply(), link_id=str(uuid4())),
            self.reply("rejected", reject_reason="schema_invalid"),
            dict(self.reply("rejected", reject_reason="schema_invalid"), correlation_id=str(uuid4())),
            dict(self.reply("rejected"), correlation_id=self.mid),
            dict(self.reply("rejected", reject_reason=PRIVATE), correlation_id=self.mid),
            self.reply("received", reject_reason="schema_invalid"), self.reply(acked_message_id=str(uuid4())),
        )):
            self.sql("UPDATE ehr_links SET state='queued',body=%s,due=0", (original,))
            with self.subTest(index=i), self.assertNoLogs(LOG), patch.object(
                self.api, "exchange", return_value=self.signed(msg)
            ) as exchange:
                self.assertEqual(self.api.dispatch(), 0)
                exchange.assert_called_once()
                state, body = self.sql("SELECT state,body FROM ehr_links")[0]
                self.assertEqual(state, "queued")
                self.assertTrue(body == original)
        self.sql("UPDATE ehr_links SET due=0")
        with patch.object(self.api, "exchange", return_value=self.signed(self.reply())):
            self.assertEqual(self.api.dispatch(), 1)
        self.assertEqual(self.sql("SELECT state,body FROM ehr_links"), [("accepted", None)])

    def test_stale_delivery_cannot_overwrite_a_newer_lease(self):
        original = self.queue()

        def late(*args, **kwargs):
            self.sql("UPDATE ehr_links SET due=due+180")
            self.db.commit()
            return self.signed(self.reply())

        with patch.object(self.api, "exchange", side_effect=late) as exchange:
            self.assertEqual(self.api.dispatch(), 0)
            exchange.assert_called_once()
        state, body = self.sql("SELECT state,body FROM ehr_links")[0]
        self.assertEqual(state, "queued")
        self.assertTrue(body == original)
