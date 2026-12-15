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
        site.conf = {}
        site.connect.side_effect = lambda **kw: setattr(site.local, "db", site.db)
        site.db.transaction_writes = 0
        stack.enter_context(patch.dict(vars(open_practice)))
        stack.enter_context(patch.dict(vars(registry)))
        stack.enter_context(patch.dict("sys.modules", {"frappe": site, "frappe.utils": Mock()}))
        self.queue = q = import_module("open_practice.registry.ehr_charge_intake")
        stack.enter_context(patch.object(q, "frappe", site))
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
            self.assertEqual(q._process(issuer, event, key, fields[-1]), 1)
            assess.assert_called_once()
            anchor.assert_called_once_with(self.owner.practice_id)
