"""Restore the synthetic 1.0 receiver using the separate registry audit anchor."""

from contextlib import closing
from copy import deepcopy
import sqlite3
from hashlib import sha256
from secrets import token_bytes
from types import SimpleNamespace
from unittest import TestCase, skipUnless
from unittest.mock import patch

from cryptography.fernet import Fernet

from open_practice.ehr_contract import EhrRefusal
from open_practice.registry.clinical_changes import ClinicalChanges
from open_practice.registry.tokens import RegistryTokens
from open_practice.registry.transport import ApiFault

import test_clinical_changes as linked
import test_recovery as registry
from test_recovery import audit, recovery
from clinical_changes_fixture import ClinicalJournal
from clinical_recovery_fixture import checkpoint, restore, resume_source


@skipUnless(linked.PATIENT and linked.CLINICAL, "requires both pinned 1.0 schemas")
class ClinicalRecoveryTests(TestCase):
    def setUp(self):
        self.v = linked.ClinicalChangeTests()
        self.addCleanup(self.v.doCleanups)
        self.v.setUp()
        self.registry = registry.RegistryRecoveryTests()
        self.addCleanup(self.registry.doCleanups)
        self.registry.setUp()
        self.site = self.registry.store
        self.practice = self.v.links.route.practice_id
        self.operator = "operator"
        self.site.records["Registry Practice", self.practice] = {"name": self.practice}
        self.site.records["Registry Roster Binding", self.operator] = {
            "name": self.operator, "practice": self.practice, "party_id": "staff-operator",
            "active": 1, "actor_kind": "human",
        }
        audit.initialize_practice_anchor(self.practice)
        self.site.conf["registry_recovery_quarantine"] = 0
        self.key = Fernet.generate_key()
        self.tokens = self.v.trial.tokens

    def head(self):
        seq, digest = audit.verified_checkpoint(self.practice)
        return {"expected_sequence": seq, "expected_digest": digest}

    def save(self):
        return checkpoint(self.v.db, self.practice, self.operator, self.head(), self.key)

    def resume(self, head):
        resume_source(self.v.db, self.practice, self.operator, head)

    def reopen(self, image, head, *, key=None, tokens=None):
        journal = restore(self.practice, head, image, key or self.key, tokens or self.tokens, self.v.channels)
        self.addCleanup(journal.db.close)
        service = self.v.trial.service()
        service.journal = journal
        return ClinicalChanges(service, schema=linked.CLINICAL, now=lambda: self.v.now)

    def isolate(self):
        self.v.trial.close()
        self.site.conf["registry_recovery_quarantine"] = 1

    def test_authenticated_pre_retirement_archive_preserves_replay_and_guard(self):
        v = self.v
        v.stage()
        event = v.receive()
        # Reproduce the prior schema in this test's disposable synthetic database.
        self.assertFalse(v.rows("SELECT * FROM retired_replies"))
        v.db.db.execute("DROP TABLE retired_replies")
        archive = self.save()
        self.isolate()
        receiver = self.reopen(*archive)
        self.assertEqual(receiver.receive(linked.CHANNEL, v.notice), event)
        changed = deepcopy(v.notice)
        changed["payload"]["resource_refs"][0]["version"] += 1
        with self.assertRaises(EhrRefusal):
            receiver.receive(linked.CHANNEL, changed)
        db = receiver.store.db
        self.assertEqual(db.execute("SELECT guard FROM facts WHERE guard IS NOT NULL").fetchone()[0], event)
        self.assertEqual(db.execute("SELECT count(*) FROM effects").fetchone()[0], 1)
        self.assertEqual(receiver.work(v.key)[0]["kind"], "hold")

    def test_authenticated_archive_preserves_retired_reply(self):
        v = self.v
        v.stage()
        event = v.receive()
        v.retire_reply()
        archive = self.save()
        self.isolate()
        receiver = self.reopen(*archive)
        self.assertEqual(receiver.receive(linked.CHANNEL, v.notice), "outcome_retired")
        self.assertEqual(receiver.store.db.execute("SELECT event FROM retired_replies").fetchone()[0], event)
        self.assertEqual(receiver.work(v.key)[0]["kind"], "hold")

    def test_separate_anchor_recovers_original_decision_guard_and_frozen_pair(self):
        v = self.v
        v.stage()
        submitted = v.submit()
        original = v.db.reconstruct(submitted)
        evidence = v.evidence()
        first, old = self.save()
        self.resume(old)
        v.notice["payload"]["retraction_reason"] = "unmapped_synthetic"
        event = v.receive()
        held, prior = self.save()
        self.resume(prior)
        decision, = [work for work in v.work() if work["charge"] == linked.SENT]
        v.changes.decide(v.key, decision["id"], "void")
        current, head = self.save()
        self.assertEqual(head["expected_sequence"], old["expected_sequence"] + 4)
        self.isolate()
        for image, known in ((first, old), (first, head), (held, prior), (held, head), (current, old)):
            with self.assertRaises(recovery.RecoveryUnavailable):
                self.reopen(image, known)
        receiver = self.reopen(current, head)
        self.assertFalse(recovery.is_serving())
        retry = deepcopy(v.notice)
        del retry["payload"]["retraction_reason"]
        self.assertEqual(receiver.receive(linked.CHANNEL, retry), event)
        work = {item["charge"]: item for item in receiver.work(v.key)}
        self.assertEqual(work[linked.DRAFT]["kind"], "hold")
        self.assertFalse(work[linked.SENT]["actions"])
        journal = receiver.store
        self.assertEqual([tuple(row) for row in journal.db.execute("SELECT action FROM claim_follow_up")],
                         [("void",)])
        peer = linked.LinkedVisit(SimpleNamespace(links=journal, chart=v.trial.chart), v.key)
        with self.assertRaises(ApiFault) as held_again:
            receiver.stage(peer, v.key, linked.case("OPC-000000003"))
        self.assertEqual(held_again.exception.code, "action_held")
        self.assertEqual(journal.db.execute("SELECT count(*) FROM clinical_events").fetchone()[0], 1)
        self.assertEqual(journal.db.execute("SELECT count(*) FROM effects").fetchone()[0], 2)
        self.assertTrue(journal.reconstruct(submitted) == original)
        self.assertEqual(sha256(original).hexdigest(), evidence[0][0][-1])
        for table, expected in zip(("frozen", "restricted", "evidence"), evidence, strict=True):
            self.assertTrue([tuple(row) for row in journal.db.execute("SELECT * FROM " + table)] == expected)
        self.assertNotIn("unmapped_synthetic", "\n".join(journal.db.iterdump()))

    def test_ordinary_registry_head_cannot_stand_in_for_the_clinical_checkpoint(self):
        self.v.stage()
        before = self.head()
        self.v.receive()
        self.assertEqual(self.head(), before)
        unbound = Fernet(self.key).encrypt(self.v.db.db.serialize())
        self.isolate()
        self.assertEqual(recovery.verify_recovery_ready({self.practice: before}), {"verified_practices": 1})
        with self.assertRaises(recovery.RecoveryUnavailable):
            self.reopen(unbound, before)

    def test_tampered_reencrypted_copies_with_identical_receipts_are_held(self):
        v = self.v
        v.stage()
        event = v.receive()
        current, head = self.save()
        modified = []
        # Alter a separate copy, never unseal the captured source.
        clone = self.enterContext(closing(sqlite3.connect(":memory:", isolation_level=None)))
        clone.deserialize(Fernet(self.key).decrypt(current))
        for statement in ("UPDATE facts SET guard=NULL WHERE guard IS NOT NULL",
                          "UPDATE facts SET guard=CASE WHEN kind='Condition' THEN guard ELSE NULL END",
                          "DELETE FROM work", "DELETE FROM effects", "DELETE FROM provenance"):
            clone.execute("SAVEPOINT fault")
            self.assertGreater(clone.execute(statement).rowcount, 0)
            if statement.startswith("UPDATE facts"):
                self.assertFalse(clone.execute("SELECT 1 FROM facts WHERE guard IS NOT NULL").fetchall())
                if "CASE" in statement:
                    changed = clone.execute("UPDATE facts SET guard=? WHERE kind='Condition'", (event,))
                    self.assertEqual(changed.rowcount, 1)
            else:
                self.assertFalse(clone.execute(statement.replace("DELETE", "SELECT 1")).fetchall())
            self.assertEqual(clone.execute("SELECT outcome FROM clinical_events").fetchall(), [(event,)])
            modified.append(Fernet(self.key).encrypt(clone.serialize()))
            clone.execute("ROLLBACK TO fault")
            clone.execute("RELEASE fault")
        self.isolate()
        for image in modified + [b"", current[:-10]]:
            with self.assertRaises(recovery.RecoveryUnavailable):
                self.reopen(image, head)
        with self.assertRaises(recovery.RecoveryUnavailable):
            self.reopen(current, head, tokens=RegistryTokens(token_bytes(32)))
        with self.assertRaises(recovery.RecoveryUnavailable):
            self.reopen(current, head, key=Fernet.generate_key())
        self.assertEqual(self.reopen(current, head).receive(linked.CHANNEL, v.notice), event)

    def test_checkpoint_does_not_copy_clinical_data_into_the_independent_trail(self):
        self.v.submit()
        self.v.receive()
        image, head = self.save()
        self.assertEqual(head, self.head())
        trail = audit._anchor_path(self.practice).read_bytes()
        records = repr(self.site.records).encode()
        for protected in (linked.REF, linked.SUBSCRIBER, self.v.key, self.v.notice["message_id"], "G0008", "EXAMPLE"):
            self.assertTrue(protected.encode() not in trail + records)
        self.assertTrue(Fernet(self.key).decrypt(image) == self.v.db.db.serialize())
        self.assertNotIn(b"clinical_events", trail)

    def test_missing_or_rolled_back_independent_record_blocks_every_copy(self):
        self.v.stage()
        earlier, old = self.save()
        path = audit._anchor_path(self.practice)
        old_trail = path.read_bytes()
        self.resume(old)
        self.v.receive()
        current, head = self.save()
        self.isolate()
        path.write_bytes(old_trail)
        for image, known in ((current, head), (earlier, old)):
            with self.assertRaises(recovery.RecoveryUnavailable):
                self.reopen(image, known)
        path.unlink()
        with self.assertRaises(recovery.RecoveryUnavailable):
            self.reopen(current, head)

    def test_failed_publication_cannot_return_a_usable_pair(self):
        self.v.stage()
        original, head = self.save()
        self.resume(head)
        self.v.receive()
        with patch.object(audit, "_append_checkpoint", side_effect=OSError):
            with self.assertRaises(audit.AuditOutcomeIndeterminate):
                self.save()
        with self.assertRaises(sqlite3.OperationalError):
            self.v.receive()
        self.isolate()
        with self.assertRaises(recovery.RecoveryUnavailable):
            self.reopen(original, head)

    def test_only_offline_trusted_source_can_seal_and_quarantined_copy_can_restore(self):
        self.v.stage()
        original = self.head()
        for channel in ("request", "job"):
            with patch.object(self.site.local, channel, object(), create=True):
                with self.assertRaises(recovery.RecoveryUnavailable):
                    self.save()
        self.site.conf["registry_recovery_quarantine"] = 1
        with self.assertRaises(recovery.RecoveryUnavailable):
            self.save()
        self.assertEqual(self.head(), original)
        self.site.conf["registry_recovery_quarantine"] = 0
        image, head = self.save()
        with self.assertRaises(recovery.RecoveryUnavailable):
            self.reopen(image, head)
        with self.assertRaises(recovery.RecoveryUnavailable):
            self.resume(original)
        operator = self.site.records["Registry Roster Binding", self.operator]
        operator["active"] = 0
        with self.assertRaises(recovery.RecoveryUnavailable):
            self.resume(head)
        operator["active"] = 1
        self.site.conf["registry_recovery_quarantine"] = 1
        for channel in ("request", "job"):
            with patch.object(self.site.local, channel, object(), create=True):
                with self.assertRaises(recovery.RecoveryUnavailable):
                    self.reopen(image, head)
        self.assertEqual(self.head(), head)

    def test_restored_receipt_cannot_replace_current_delivery_authority(self):
        v = self.v
        v.stage()
        v.revoke()
        event = v.receive()
        image, head = self.save()
        self.isolate()
        v.channels.clear()
        receiver = self.reopen(image, head)
        with self.assertRaises(EhrRefusal):
            receiver.receive(linked.CHANNEL, v.notice)
        v.channels[linked.CHANNEL] = v.grant
        self.assertEqual(receiver.receive(linked.CHANNEL, v.notice), event)
        self.assertIsNone(receiver.store.active(v.key))

    def test_resuming_source_invalidates_backup_before_next_withdrawal(self):
        self.v.stage()
        image, saved = self.save()
        with self.assertRaises(sqlite3.OperationalError):
            self.v.receive()
        self.resume(saved)
        advanced = self.head()
        self.v.receive()
        self.isolate()
        for head in (saved, advanced):
            with self.assertRaises(recovery.RecoveryUnavailable):
                self.reopen(image, head)
        self.assertFalse(recovery.is_serving())

    def test_publication_failure_keeps_source_locked(self):
        self.v.stage()
        image, saved = self.save()
        with patch.object(audit, "_append_checkpoint", side_effect=OSError):
            with self.assertRaises(audit.AuditOutcomeIndeterminate):
                self.resume(saved)
        with self.assertRaises(sqlite3.OperationalError):
            self.v.receive()
        self.isolate()
        with self.assertRaises(recovery.RecoveryUnavailable):
            self.reopen(image, saved)

    def test_second_practice_cannot_share_a_checkpoint(self):
        self.v.stage()
        initial = self.head()
        self.v.db.db.execute("INSERT INTO staff VALUES ('other', 'office', 'staff', 0)")
        with self.assertRaises(recovery.RecoveryUnavailable):
            self.save()
        self.assertEqual(self.head(), initial)

    def test_a_different_sealed_source_cannot_resume_this_journal(self):
        self.v.stage()
        _, own = self.save()
        second = self.registry.practice
        operator = "other-operator"
        self.site.records["Registry Practice", second] = {"name": second}
        self.site.records["Registry Roster Binding", operator] = {
            "name": operator, "practice": second, "party_id": "another-staff-id",
            "active": 1, "actor_kind": "human",
        }
        other = ClinicalJournal(":memory:", self.tokens, {})
        self.addCleanup(other.db.close)
        other.db.execute("INSERT INTO staff VALUES (?,?,?,1)", (second, "office", operator))
        seq, digest = audit.verified_checkpoint(second)
        initial = {"expected_sequence": seq, "expected_digest": digest}
        _, theirs = checkpoint(other, second, operator, initial, self.key)
        with self.assertRaises(recovery.RecoveryUnavailable):
            resume_source(self.v.db, second, operator, theirs)
        with self.assertRaises(recovery.RecoveryUnavailable):
            resume_source(other, self.practice, self.operator, own)
        self.assertEqual(self.head(), own)
        self.assertEqual(audit.verified_checkpoint(second), (theirs["expected_sequence"], theirs["expected_digest"]))
        for journal in (other, self.v.db):
            self.assertEqual(journal.db.execute("PRAGMA query_only").fetchone()[0], 1)
