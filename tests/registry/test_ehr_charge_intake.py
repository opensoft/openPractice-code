"""Synthetic EB-13 notification dispatch to PR-15. No Frappe site or network required."""

from contextlib import ExitStack
from importlib import import_module
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

import open_practice
import open_practice.registry as registry
from open_practice.ehr_contract import EhrRefusal


class SignedChargeTest(TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.site = site = Mock()
        site.db._cursor.rowcount = 1
        site.conf = {}
        site.connect.side_effect = lambda **kw: setattr(site.local, "db", site.db)
        site.db.transaction_writes = 0
        stack.enter_context(patch.dict(vars(open_practice)))
        stack.enter_context(patch.dict(vars(registry)))
        stack.enter_context(patch.dict("sys.modules", {"frappe": site, "frappe.utils": Mock()}))
        self.queue = q = import_module("open_practice.registry.ehr_charge_intake")
        stack.enter_context(patch.object(q, "frappe", site))
        self.serving = q._serving
        self.serve = stack.enter_context(patch.object(q, "_serving"))
        self.single = q._single_worker
        stack.enter_context(patch.object(q, "_single_worker", side_effect=lambda: q._drain()))
        stack.enter_context(patch.object(q.audit, "_master_key", return_value=b"K"*32))
        self.owner = q.audit.ChargeIntake("practice", "office", "staff")
        self.visit = q._Visit("link", "visit", "booking", "2026-12-14", "patient", self.owner)
        self.peer = SimpleNamespace(link="link", tenant="t", chart="c", scope="s")
        self.notice = dict(message_id="d88a6c0c-adde-4549-a3f6-49474d3a53bd", message_type="encounter.documentation_final",
                           payload=dict(resource_refs=[dict(resource_type="Encounter", id="visit", version=1)]))

    def test_opt_in_only(self):
        self.queue.stage(self.peer, self.notice)
        self.assertEqual(0, self.queue.assess_due())
        self.site.db.sql.assert_not_called()

    def test_ambiguous_notice_never_stages(self):
        self.site.conf[self.queue.OPTION] = 1
        self.notice["payload"]["resource_refs"] *= 2
        with self.assertRaises(ValueError):
            self.queue.stage(self.peer, self.notice)
        self.site.db.sql.assert_not_called()

    def test_only_receipt_coordinates_and_digests_are_stored(self):
        q = self.queue
        self.site.conf[q.OPTION] = 1
        with patch.object(q, "_visit", return_value=self.visit), patch.object(q, "config"):
            q.stage(self.peer, self.notice)
        fields = self.site.db.sql.call_args.args[1][:-1]
        self.assertEqual(fields[1], self.notice["message_id"])
        self.assertEqual(fields[-1], q._proof(fields[:-1]))
        self.assertNotIn("visit", repr(fields))
        self.assertNotIn("patient", repr(fields))
        self.assertNotIn("staff", repr(fields))
        self.assertNotEqual(fields[-1], q._proof((*fields[:-2], "changed")))

    def test_pending_blocks_even_if_switch_is_now_off(self):
        self.site.db.sql.return_value = [(1,)]
        with self.assertRaises(ValueError):
            self.queue.require_clear(self.peer, "visit")
        self.site.db.sql.return_value = []
        self.queue.require_clear(self.peer, "visit")

    def test_dirty_session_refused(self):
        q = self.queue
        self.site.conf[q.OPTION] = 1
        self.site.db.transaction_writes = 1
        with patch.object(q.recovery, "require_serving"), self.assertRaises(EhrRefusal):
            q.assess_due()
        self.site.db.commit.assert_not_called()
        self.site.db.rollback.assert_not_called()

    def test_error_is_isolated_and_generic(self):
        q = self.queue
        self.site.conf[q.OPTION] = 1
        self.site.db.sql.side_effect = [[("a","b","c"), ("d","e","f")], []]
        with patch.object(q.recovery, "require_serving"), patch.object(
            q, "_process", side_effect=[ValueError("clinical detail"), 1],
        ) as consume, self.assertRaisesRegex(RuntimeError, "^Signed visit reconciliation needs attention") as raised:
            q.assess_due()
        self.assertIsNone(raised.exception.__context__)
        self.assertEqual(consume.call_count, 2)
        self.assertEqual(self.site.db.rollback.call_count, 2)
        self.site.db.commit.assert_called_once()
        self.assertEqual(self.site.db.sql.call_args.args[1][1:3], ("a", "b"))

    def test_integration_proof_is_only_for_its_charge_rows(self):
        q = self.queue
        event = dict(actor_id=self.owner.role, role=self.owner.role, source="integration", reason_code=None)
        rows = [dict(doctype="Registry Charge Reconciliation")]
        self.assertTrue(q.audit._valid_origin(event, rows))
        self.assertFalse(q.audit._valid_origin(event, [dict(doctype="Registry Role Review Work")]))
        self.assertFalse(q.audit._valid_origin(dict(event, actor_id="staff"), rows))

    def test_retry_storage_failure_discloses_neither_exception(self):
        q = self.queue
        self.site.conf[q.OPTION] = 1
        self.site.db.sql.side_effect = [[("a", "b", "c")], OSError("storage detail")]
        caller = self.site.local.db
        with patch.object(q.recovery, "require_serving"), patch.object(
            q, "_process", side_effect=ValueError("clinical detail"),
        ), self.assertRaisesRegex(RuntimeError, "^Signed visit reconciliation needs attention") as raised:
            q.assess_due()
        self.assertIsNone(raised.exception.__context__)
        self.assertIs(self.site.local.db, caller)
        self.site.db.close.assert_called_once()

    def test_subset_and_verified_successors_only(self):
        q = self.queue
        self.site.db.sql.return_value = [("e", None, "e"), ("c", "b", "c"), ("b", "a", None)]
        self.assertFalse(q._current_targets("s", self.visit, "rev", '["e"]'))
        self.assertTrue(q._current_targets("s", self.visit, "rev", '["e", "a"]'))
        self.site.db.sql.side_effect = [self.site.db.sql.return_value, [], self.site.db.sql.return_value]
        for missing in ('["unrelated"]', '[]'):
            with self.assertRaises(ValueError):
                q._current_targets("s", self.visit, "rev", missing)

    def test_receipt_rolls_back_with_staging_and_replay_is_read_only(self):
        import sqlite3
        from pathlib import Path
        from tempfile import TemporaryDirectory

        from open_practice.clinical_facts import Receiver

        with TemporaryDirectory() as tmp:
            ledger = Path(tmp) / "site.db"
            peer = Mock(tenant="t", chart="c", scope="s")
            peer.unpack.return_value = self.notice
            receiver = Receiver(peer, ledger)
            stage = Mock(side_effect=ValueError("unavailable"))
            with self.assertRaises(ValueError):
                receiver.receive(b"packet", on_final=stage)
            with sqlite3.connect(ledger) as conn:
                self.assertEqual(conn.execute("SELECT COUNT(*) FROM receipts").fetchone(), (0,))
            conn.close()
            stage.side_effect = None
            receiver.receive(b"packet", on_final=stage)
            receiver.receive(b"packet", on_final=stage)
            self.assertEqual(stage.call_count, 2)

    def test_changed_receipt_or_routing_blocks_before_projection(self):
        q = self.queue
        self.site.conf[q.OPTION] = 1
        with ExitStack() as stack:
            for name in ("_authorize", "config", "locked"):
                stack.enter_context(patch.object(q, name))
            stack.enter_context(patch.object(q.audit, "_lock_practice"))
            stack.enter_context(patch.object(q, "_visit", return_value=self.visit))
            stack.enter_context(patch.object(q, "channel", return_value=self.peer))
            assess = stack.enter_context(patch.object(q, "_assess", return_value="event"))
            anchor = stack.enter_context(patch.object(q.audit, "commit_and_anchor"))
            q.stage(self.peer, self.notice)
            fields = self.site.db.sql.call_args.args[1]
            issuer, event, _, content, key = fields[:5]
            valid = [*fields[2:-1], content]
            for index in range(len(valid)):
                changed = valid.copy()
                changed[index] = "wrong"
                self.site.db.sql.return_value = [changed]
                with self.assertRaises(ValueError):
                    q._process(issuer, event, key, fields[-1])
            assess.assert_not_called()
            anchor.assert_not_called()
            self.site.db.sql.return_value = [valid]
            self.site.db._cursor.rowcount = 1
            self.assertEqual(q._process(issuer, event, key, fields[-1]), 1)
            assess.assert_called_once()
            anchor.assert_called_once_with(self.owner.practice_id)

    def test_early_correction_requires_durable_signed_history_before_replay(self):
        import json
        import sqlite3
        from pathlib import Path
        from tempfile import TemporaryDirectory

        from open_practice.clinical_facts import Receiver, _ReceivedHistory
        from open_practice.ehr_wire import CORRECT

        q = self.queue
        peer = Mock(scope="s", chart="c", tenant="t", subscriber="patient")
        original = self.notice["payload"]["resource_refs"][0]
        current = dict(original, version=2)
        correction = dict(message_id="1d81accd-e93d-42bc-9ce1-7ab7fb1bdd73", message_type=CORRECT,
                          payload=dict(resource_refs=[current], supersedes=[original]))
        targets = json.dumps([q.fingerprint(q.identity(original))])
        with TemporaryDirectory() as temp, ExitStack() as stack:
            path = Path(temp) / "ledger.db"
            receiver = Receiver(peer, path)
            peer.unpack.return_value = self.notice
            receiver.receive(b"final")
            peer.unpack.return_value = correction
            receiver.receive(b"correct")
            self.assertTrue(peer.pack.call_args.args[1]["retry"])
            db = sqlite3.connect(path)
            stack.callback(db.close)

            def read(*args):
                self.assertTrue(_ReceivedHistory(db, "s").observe(
                    current, q.fingerprint("visit"), "signed", None,
                ))
                db.execute("INSERT OR IGNORE INTO evidence VALUES(?,?,?)",
                           ("s", "revision", q.fingerprint(q.identity(current))))
                return SimpleNamespace(service_date=self.visit.day, subscriber_ref="patient", revision="revision")

            def sql(statement, values):
                return db.execute(statement.replace("ehr_", "").replace(" FOR UPDATE", "").replace("%s", "?"),
                                  values).fetchall()

            self.site.db.sql.side_effect = sql
            self.site.db.commit.side_effect = db.commit
            stack.enter_context(patch.object(q, "config"))
            stack.enter_context(patch.object(q, "_visit", return_value=self.visit))
            stack.enter_context(patch.object(q, "channel", return_value=peer))
            auth = stack.enter_context(patch.object(q, "_authorize"))
            stack.enter_context(patch("open_practice.ehr_site._queued_projection", side_effect=read))
            assess = stack.enter_context(patch.object(q.charge_reconciliation, "assess_fact",
                                                     return_value=dict(status="held", work_ids=["w"])))
            record = stack.enter_context(patch.object(q.audit, "record_event", return_value="assessed"))
            args = (self.visit, {}, Mock(), peer, self.notice["message_id"], targets, Mock())
            self.serve.side_effect = q.recovery.RecoveryUnavailable("quarantine")
            with self.assertRaises(q.recovery.RecoveryUnavailable):
                q._assess(*args)
            db.rollback()
            self.site.db.commit.assert_not_called()
            self.assertFalse(db.execute("SELECT * FROM evidence").fetchall())
            self.serve.side_effect = None
            with self.assertRaisesRegex(ValueError, "Pending clinical correction"):
                q._assess(*args)
            db.rollback()
            assess.assert_not_called()
            record.assert_not_called()
            receiver.receive(b"correct")
            self.assertFalse(peer.pack.call_args.args[1].get("retry"))
            auth.side_effect = ValueError("grant changed")
            with self.assertRaisesRegex(ValueError, "grant changed"):
                q._assess(*args)
            db.rollback()
            assess.assert_not_called()
            auth.side_effect = None
            self.assertEqual(q._assess(*args), "assessed")
            assess.assert_called_once()
            self.assertTrue(record.call_args.kwargs["after"]["superseded"])

    def test_scheduled_reply_rechecks_before_authenticating(self):
        from open_practice import ehr_site

        gate, peer = Mock(), Mock(scope="s", version="2.0", key=b"k")
        peer.unpack.return_value = dict(message_type="facts.result")
        peer.pack.return_value = b"challenge"
        self.site.db.sql.return_value = []
        events = []
        self.site.db.rollback.side_effect = lambda: events.append("released")
        peer.unpack.side_effect = lambda *a: events.append("opened") or dict(message_type="facts.result")

        def send(*args):
            events.append("transport")
            return b"reply"

        def resume():
            events.append("locked")
            return gate, peer

        with patch.object(ehr_site, "frappe", self.site), patch.object(ehr_site, "exchange", side_effect=send), \
                patch.object(ehr_site, "SiteLedger"), patch.object(ehr_site, "Receiver") as receiver, \
                patch.object(ehr_site, "_check_queued_withdrawals") as checked:
            receive = receiver.return_value._accept_facts
            receive.return_value = SimpleNamespace(revision="rev")
            self.assertEqual(ehr_site._queued_projection("visit", {}, "link", gate, peer, resume).revision, "rev")
            self.assertEqual(events, ["released", "transport", "locked", "opened"])
            nonce = peer.pack.call_args.args[1]["nonce"]
            peer.unpack.assert_called_once_with("response/" + nonce, b"reply")
            peer.validate.assert_called_once()
            checked.assert_called_once_with("s", "rev", 0)
            for replacement in (Mock(scope="s", key=b"old", version="2.0"),
                                Mock(scope="other", key=b"k", version="2.0"),
                                Mock(scope="s", key=b"k", version="1.0")):
                with self.assertRaises(ValueError):
                    ehr_site._queued_projection("visit", {}, "link", gate, peer, lambda: (gate, replacement))
            with self.assertRaises(ValueError):
                ehr_site._queued_projection("visit", {}, "link", gate, peer, lambda: (Mock(), peer))
            with self.assertRaises(PermissionError):
                ehr_site._queued_projection("visit", {}, "link", gate, peer, Mock(side_effect=PermissionError))
            peer.unpack.assert_called_once()
            receive.assert_called_once()

    def test_only_matching_previously_resolved_exceptions_can_clear(self):
        from open_practice import ehr_site

        with patch.object(ehr_site, "frappe", self.site):
            resolved = 42
            for rows in ([], [(43, 500, None)], [(42, 500, "a")], [(0, None, None)]):
                self.site.db.sql.return_value = rows
                with self.assertRaises(ValueError):
                    ehr_site._check_queued_withdrawals("s", "rev", resolved)
            self.site.db.sql.return_value = [(42, 500, None), (None, None, None), (0, 50, None)]
            ehr_site._check_queued_withdrawals("s", "rev", resolved)
            self.assertEqual(self.site.db.sql.call_args.args[1], ("s", "rev"))

    def test_second_worker_discards_late_reply(self):
        q = self.queue
        current = SimpleNamespace(visit=self.visit, cfg={}, gate=Mock(), peer=Mock(), proof="proof",
                                  assessed="", targets="[]")
        for late in (None, SimpleNamespace(assessed="done")):
            with patch.object(q, "_lock_notice", side_effect=[current, late]), \
                    patch.object(q.recovery, "require_serving"), \
                    patch.object(q, "_assess", side_effect=lambda *args: args[-1]()):
                self.assertEqual(q._process("issuer", "event", "key", 0), 0)
        self.site.db.commit.assert_not_called()
        self.site.db.sql.assert_not_called()

    def test_changed_receipt_at_return_never_opens_reply(self):
        q = self.queue
        self.site.conf[q.OPTION] = 1
        with ExitStack() as stack:
            for name in ("_authorize", "config", "locked"):
                stack.enter_context(patch.object(q, name))
            stack.enter_context(patch.object(q.audit, "_lock_practice"))
            stack.enter_context(patch.object(q, "_visit", return_value=self.visit))
            stack.enter_context(patch.object(q, "channel", return_value=self.peer))
            stack.enter_context(patch.object(q, "_assess", side_effect=lambda *args: args[-1]()))
            anchor = stack.enter_context(patch.object(q.audit, "commit_and_anchor"))
            q.stage(self.peer, self.notice)
            fields = self.site.db.sql.call_args.args[1]
            issuer, event, _, content, key = fields[:5]
            original = (*fields[2:-1], content)
            self.notice["payload"]["resource_refs"][0]["version"] = 2
            q.stage(self.peer, self.notice)
            second = self.site.db.sql.call_args.args[1]
            self.assertNotEqual(fields[5], second[5])
            self.assertNotEqual(fields[-2], second[-2])
            for replacement in ((*fields[2:-1], "changed"), (*second[2:-1], second[3])):
                self.site.db.sql.side_effect = [[original], [replacement]]
                with self.assertRaises(ValueError):
                    q._process(issuer, event, key, fields[-1])
            anchor.assert_not_called()
            self.site.db.commit.assert_not_called()

    def test_changed_configuration_stops_this_job_and_remaining_batch(self):
        q = self.queue
        self.site.conf[q.OPTION] = 1
        with patch.object(q.recovery, "require_serving"), patch.object(q, "Path") as file:
            file.return_value.read_bytes.return_value = q.json.dumps(self.site.conf).encode()
            self.serving()
            for option in (q.OPTION, "registry_recovery_quarantine", "ehr_exchange"):
                changed = {**self.site.conf, option: 0 if option == q.OPTION else 1}
                file.return_value.read_bytes.return_value = q.json.dumps(changed).encode()
                with self.assertRaises(q.recovery.RecoveryUnavailable):
                    self.serving()
        self.site.db.sql.return_value = [("a", "b", "c"), ("d", "e", "f")]
        self.serve.side_effect = [None, q.recovery.RecoveryUnavailable("stopped")]
        with patch.object(q, "_process", side_effect=ValueError) as process, \
                self.assertRaises(q.recovery.RecoveryUnavailable):
            q._drain()
        process.assert_called_once()
        self.site.db.sql.assert_called_once()
        self.site.db.commit.assert_not_called()

    def test_one_worker_per_site_releases_after_failure(self):
        q = self.queue
        self.site.local.site = "synthetic.test"
        self.site.db.sql.side_effect = [[(0,)], [(1,)], [(1,)]]
        with patch.object(q, "_drain", side_effect=ValueError) as drain:
            self.assertEqual(self.single(), 0)
            drain.assert_not_called()
            with self.assertRaises(ValueError):
                self.single()
        first, second, release = self.site.db.sql.call_args_list
        self.assertEqual(first, second)
        self.assertEqual(first.args[1], release.args[1])
        self.assertIn("RELEASE_LOCK", release.args[0])

    def test_completed_job_does_not_report_a_retry_failure(self):
        q = self.queue
        self.site.db._cursor.rowcount = 0
        self.site.db.sql.side_effect = [[("a", "b", "c")], []]
        with patch.object(q, "_process", side_effect=ValueError):
            self.assertEqual(q._drain(), 0)
        self.site.db.commit.assert_called_once()

    def test_quarantine_while_relocking_prevents_opening_reply(self):
        q = self.queue
        current = SimpleNamespace(visit=self.visit, cfg={}, gate=Mock(), peer=Mock(), proof="proof",
                                  assessed="", targets="[]")
        self.serve.side_effect = [None, None, q.recovery.RecoveryUnavailable("quarantine")]
        self.site.db.sql.return_value = [("issuer", "event", "key")]
        opened = Mock()

        def assess(*args):
            args[-1]()
            opened()

        with patch.object(q, "_lock_notice", return_value=current) as lock, \
                patch.object(q, "_assess", side_effect=assess), self.assertRaises(q.recovery.RecoveryUnavailable):
            q._drain()
        self.assertEqual(lock.call_count, 2)
        opened.assert_not_called()
        self.site.db.commit.assert_not_called()
        self.site.db.sql.assert_called_once()
        self.assertEqual(self.site.db.rollback.call_count, 2)

    def test_resolutions_in_same_second_invalidate_only_earlier_challenges(self):
        import sqlite3
        from uuid import uuid4

        from open_practice import ehr_site as api

        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        db.executescript("""
            CREATE TABLE ehr_withdrawal_review(scope,ref,event,content,actor,evidence,resolved,
                resolution_seq INTEGER NOT NULL DEFAULT 0);
            CREATE TABLE ehr_unresolved_withdrawals(scope,ref);
            CREATE TABLE ehr_receipts(issuer,event,content);
            CREATE TABLE ehr_evidence(scope,revision,ref);
        """)

        def query(statement, params):
            cursor = db.execute(statement.replace("%s", "?").replace(" FOR UPDATE", ""), params)
            self.site.db._cursor.rowcount = cursor.rowcount
            return cursor.fetchall()

        self.site.db.sql.side_effect = query
        self.site.session.user = "synthetic"
        target = self.notice["payload"]["resource_refs"][0]
        ref = api.fingerprint(api.identity(target))
        issuer = api.fingerprint(["t", "c"])
        with ExitStack() as patching:
            for name in ("require", "locked"):
                patching.enter_context(patch.object(api, name))
            patching.enter_context(patch.object(api, "config", return_value=dict(tenant="t", chart="c")))
            patching.enter_context(patch.object(api, "frappe", self.site))
            patching.enter_context(patch.object(api, "channel", return_value=self.peer))
            patching.enter_context(patch.object(api, "time", Mock(time=Mock(return_value=12345))))
            for sequence in (1, 2):
                prior = api._resolution_sequence("s")
                self.assertEqual(prior, sequence - 1)
                event = str(uuid4())
                db.execute("INSERT INTO ehr_receipts VALUES(?,?,?)", (issuer, event, "proof"))
                db.execute("INSERT INTO ehr_unresolved_withdrawals VALUES(?,?)", ("s", ref))
                db.execute("INSERT INTO ehr_withdrawal_review(scope,ref,event,content) VALUES(?,?,?,?)",
                           ("s", ref, event, "proof"))
                api.resolve_unseen("link", event, target, str(uuid4()))
                db.commit()
                self.assertEqual(api._resolution_sequence("s"), sequence)
                self.assertEqual(api._resolution_sequence("other"), 0)
                db.execute("INSERT INTO ehr_evidence VALUES(?,?,?)", ("s", "rev", ref))
                with self.assertRaises(ValueError):
                    api._check_queued_withdrawals("s", "rev", prior)
                db.rollback()
                self.assertFalse(db.execute("SELECT * FROM ehr_evidence").fetchall())
                db.execute("INSERT INTO ehr_evidence VALUES(?,?,?)", ("s", "rev", ref))
                api._check_queued_withdrawals("s", "rev", sequence)
                db.rollback()
