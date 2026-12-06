"""Earlier snapshots must honor the separately published patient removal."""

from copy import deepcopy
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

from test_redaction import GUARANTOR, PATIENT, RedactionStore, audit
from open_practice.registry.context import RegistryActor

with patch.dict("sys.modules", {"frappe": Mock()}):
    from open_practice.registry import recovery


class RestoredStore(RedactionStore):
    def get_value(self, doctype, name, fields, **kwargs):
        if isinstance(name, dict):
            for (kind, record_id), row in (self.records | self.pending).items():
                if kind == doctype and (kind, record_id) not in self.deleted and self.matches(row, name):
                    return super().get_value(doctype, record_id, fields, **kwargs)
            return None
        return super().get_value(doctype, name, fields, **kwargs)

    def delete(self, doctype, filters):
        if self.get_value(doctype, filters, "name") is not None:
            self.deleted.add((doctype, filters["name"]))


class RegistryRecoveryTests(TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.actor = RegistryActor("synthetic-reviewer", "synthetic-staff-party", "registry_reviewer",
                                   "synthetic-practice", "synthetic-office")
        self.practice = self.actor.practice_id
        self.store = RestoredStore(str(Path(directory.name).resolve()))
        self.store.conf["registry_recovery_quarantine"] = 1
        self.store.local = SimpleNamespace(request=None)
        self.store.flags = SimpleNamespace(disable_traceback=False)
        self.store.db.rollback.side_effect = self.store.rollback
        for module in (audit, recovery):
            override = patch.object(module, "frappe", self.store)
            override.start()
            self.addCleanup(override.stop)
        shared_audit = patch.object(recovery, "audit", audit)
        shared_audit.start()
        self.addCleanup(shared_audit.stop)
        audit.initialize_practice_anchor(self.practice)

    def audited_value(self, owner, label):
        event_id = audit.record_event(
            self.actor, action="synthetic_audited_write", request_id="synthetic-restore-source",
            subjects=[owner], after={"value": label}, value_owner=owner,
        )
        audit.commit_and_anchor(self.practice)
        row = self.store.records["Registry Audit Event", event_id]
        return json.loads(row["metadata"])["values"]["after"]

    def prepare_older_snapshot(self, *, gap=False):
        patient_ref = self.audited_value(PATIENT, "synthetic removed audit value")
        guarantor_ref = self.audited_value(GUARANTOR, "synthetic surviving guarantor value")
        inventory = [
            ["Registry Contact Version", "synthetic-patient-contact"],
            ["Registry Patient Role", PATIENT],
        ]
        for doctype, name in inventory:
            self.store.records[doctype, name] = {
                "name": name, "practice": self.practice, "patient": PATIENT, "party": "synthetic-source-party",
            }
        snapshot = deepcopy(self.store.records)
        anchor = audit._anchor_path(self.practice)
        old_anchor = anchor.read_bytes()
        if gap:
            audit.record_event(self.actor, action="unavailable_later_event", request_id="synthetic-gap",
                               subjects=["synthetic-other-row"])
            audit.commit_and_anchor(self.practice)
        for doctype, name in inventory:
            self.store.db.delete(doctype, {"practice": self.practice, "name": name})
        receipt = audit.redact_removed_patient(
            self.actor, PATIENT, expected_values=[patient_ref["value_id"]], request_id="synthetic-remove",
            removed_rows=inventory, removal_scope={"removed": ["patient_role", "patient_contacts"], "retained": []},
            receipt_office=self.actor.office_id,
        )
        audit.commit_and_anchor(self.practice)
        with audit._open_anchor(anchor) as stream:
            sequence, digest = audit._read_checkpoint(stream, self.practice)
        expected = {"expected_sequence": sequence, "expected_digest": digest}
        self.store.records = snapshot
        return expected, receipt, patient_ref, guarantor_ref, old_anchor

    def replay(self, expected):
        return recovery.replay_patient_removals(self.practice, **expected)

    def test_replays_exact_removal_with_original_events_and_keeps_quarantine(self):
        expected, receipt, patient_ref, guarantor_ref, _ = self.prepare_older_snapshot()
        anchored = audit._anchor_path(self.practice).read_bytes()
        with self.assertRaises(audit.AuditUnavailable):
            audit.verify_practice(self.practice)
        applied = self.replay(expected)
        self.assertEqual(applied["replayed_tombstones"], [receipt["tombstone_id"]])
        self.assertEqual(applied["sequence"], expected["expected_sequence"])
        self.assertEqual(audit.verify_practice(self.practice), applied["sequence"])
        self.assertEqual(audit._anchor_path(self.practice).read_bytes(), anchored)
        self.assertNotIn(("Registry Patient Role", PATIENT), self.store.records)
        self.assertNotIn(("Registry Contact Version", "synthetic-patient-contact"), self.store.records)
        for doctype in ("Registry Audit Value", "Registry Audit Key"):
            self.assertNotIn((doctype, patient_ref["value_id"]), self.store.records)
        self.assertEqual(audit._decrypt_value(self.practice, guarantor_ref),
                         {"value": "synthetic surviving guarantor value"})
        self.assertEqual(self.replay(expected)["replayed_tombstones"], [])
        self.assertEqual(self.store.conf["registry_recovery_quarantine"], 1)

    def test_refuses_consistent_but_truncated_anchor_against_current_watermark(self):
        expected, _, _, _, previous = self.prepare_older_snapshot()
        audit._anchor_path(self.practice).write_bytes(previous)
        self.assertEqual(audit.verify_practice(self.practice), 2)
        before = deepcopy(self.store.records)
        with self.assertRaisesRegex(recovery.RecoveryUnavailable, "does not match the trusted checkpoint"):
            self.replay(expected)
        self.assertEqual(self.store.records, before)

    def test_uncovered_audit_sequence_refuses_before_any_mutation(self):
        expected, _, _, _, _ = self.prepare_older_snapshot(gap=True)
        before = deepcopy(self.store.records)
        self.store.db.delete.reset_mock()
        with self.assertRaisesRegex(recovery.RecoveryUnavailable, "do not cover the restored audit sequence"):
            self.replay(expected)
        self.store.db.delete.assert_not_called()
        self.assertEqual(self.store.records, before)
        self.assertEqual(self.store.pending, {})
        self.assertEqual(self.store.deleted, set())

    def test_replay_is_refused_on_a_serving_site_or_inside_a_request(self):
        expected, _, _, _, _ = self.prepare_older_snapshot()
        before = deepcopy(self.store.records)
        self.store.conf["registry_recovery_quarantine"] = 0
        with self.assertRaises(recovery.RecoveryUnavailable):
            self.replay(expected)
        self.store.conf["registry_recovery_quarantine"] = 1
        self.store.local.request = object()
        with self.assertRaises(recovery.RecoveryUnavailable):
            self.replay(expected)
        self.assertEqual(self.store.records, before)

    def test_held_site_denies_requests_even_after_successful_replay(self):
        expected, _, _, _, _ = self.prepare_older_snapshot()
        with self.assertRaises(recovery.RecoveryUnavailable):
            recovery.require_serving()
        self.replay(expected)
        with self.assertRaises(recovery.RecoveryUnavailable):
            recovery.require_serving()
        self.store.conf["registry_recovery_quarantine"] = 0
        recovery.require_serving()

    def test_signed_inventory_cannot_remove_a_row_rebound_to_another_patient(self):
        expected, _, _, _, _ = self.prepare_older_snapshot()
        changed = self.store.records["Registry Contact Version", "synthetic-patient-contact"]
        changed["patient"] = GUARANTOR
        snapshot = deepcopy(self.store.records)
        with self.assertRaisesRegex(recovery.RecoveryUnavailable, "evidence failed verification"):
            self.replay(expected)
        self.assertEqual(self.store.records, snapshot)
        self.assertEqual(self.store.pending, {})
        self.assertEqual(self.store.deleted, set())

    def test_failed_integrity_check_after_replay_rolls_back_deletions_and_events(self):
        expected, _, _, guarantor_ref, _ = self.prepare_older_snapshot()
        self.store.records.pop(("Registry Audit Key", guarantor_ref["value_id"]))
        before = deepcopy(self.store.records)
        self.store.db.delete.reset_mock()
        with self.assertRaisesRegex(recovery.RecoveryUnavailable, "evidence failed verification"):
            self.replay(expected)
        self.store.db.delete.assert_any_call("Registry Patient Role", {"name": PATIENT, "practice": self.practice})
        self.assertEqual(self.store.records, before)
        self.assertEqual(self.store.pending, {})
        self.assertEqual(self.store.deleted, set())

