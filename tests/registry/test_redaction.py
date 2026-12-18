"""Evidence required before an erased patient audit value is accepted as absent."""

from copy import deepcopy
from importlib.util import find_spec
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase, skipUnless
from unittest.mock import patch

from test_audit import TransactionStore, audit
from open_practice.registry.context import RegistryActor


PATIENT = "synthetic-erroneous-patient"
GUARANTOR = "synthetic-surviving-guarantor"


class RedactionStore(TransactionStore):
    def __init__(self, anchor_dir):
        super().__init__(anchor_dir)
        self.deleted = set()
        self.db.delete.side_effect = self.delete

    def get_value(self, doctype, name, fields, **kwargs):
        if (doctype, name) in self.deleted:
            return None
        return super().get_value(doctype, name, fields, **kwargs)

    def delete(self, doctype, filters):
        name = filters["name"]
        row = self.get_value(doctype, name, "practice")
        if row == filters["practice"]:
            self.deleted.add((doctype, name))

    def commit(self):
        for coordinate in self.deleted:
            self.pending.pop(coordinate, None)
            self.records.pop(coordinate, None)
        self.deleted.clear()
        super().commit()

    def rollback(self):
        self.deleted.clear()
        self.pending.clear()


@skipUnless(find_spec("cryptography"), "Cryptography is exercised on the Frappe bench.")
class RegistryRedactionTests(TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.actor = RegistryActor("synthetic-roster", "synthetic-staff-party", "registry_reviewer",
                                   "synthetic-practice", "synthetic-office")
        self.practice = self.actor.practice_id
        self.store = RedactionStore(str(Path(directory.name).resolve()))
        override = patch.object(audit, "frappe", self.store)
        override.start()
        self.addCleanup(override.stop)
        audit.initialize_practice_anchor(self.practice)

    def record(self, owner, label):
        event_id = audit.record_event(
            self.actor, action="synthetic_audited_write", request_id="synthetic-write-request",
            subjects=[owner], after={"value": label}, value_owner=owner,
        )
        audit.commit_and_anchor(self.practice)
        row = self.store.records["Registry Audit Event", event_id]
        return event_id, json.loads(row["metadata"])["values"]["after"]

    def redact(self, refs):
        return audit.redact_removed_patient(
            self.actor, PATIENT, expected_values=[ref["value_id"] for ref in refs],
            request_id="synthetic-removal-request",
        )

    def test_signed_redaction_removes_patient_value_and_key_and_keeps_other_role(self):
        patient_event, patient_ref = self.record(PATIENT, "synthetic private patient value")
        _, guarantor_ref = self.record(GUARANTOR, "synthetic shared identity evidence")
        original = deepcopy(self.store.records["Registry Audit Event", patient_event])
        receipt = self.redact([patient_ref])
        audit.commit_and_anchor(self.practice)

        for doctype in ("Registry Audit Value", "Registry Audit Key"):
            self.assertNotIn((doctype, patient_ref["value_id"]), self.store.records)
            self.assertIn((doctype, guarantor_ref["value_id"]), self.store.records)
        self.assertEqual(self.store.records["Registry Audit Event", patient_event], original)
        self.assertEqual(audit.verify_practice(self.practice), 4)
        self.assertEqual(audit._decrypt_value(self.practice, guarantor_ref),
                         {"value": "synthetic shared identity evidence"})
        with self.assertRaises(audit.AuditUnavailable):
            audit._decrypt_value(self.practice, patient_ref)
        event = json.loads(self.store.records["Registry Audit Event", receipt["tombstone_id"]]["metadata"])
        self.assertEqual(event["subjects"], [PATIENT])
        self.assertEqual(event["actor_id"], self.actor.roster_id)
        self.assertEqual(event["reason_code"], "recorded_in_error")
        self.assertEqual(event["values"], {})
        self.assertEqual(event["backup_copies"], "age_out_on_backup_schedule")

    def test_unclassified_legacy_value_holds_patient_redaction(self):
        audit.record_event(
            self.actor, action="update_patient", request_id="synthetic-legacy-request",
            subjects=[PATIENT], after={"value": "synthetic legacy evidence"},
        )
        audit.commit_and_anchor(self.practice)
        with self.assertRaises(audit.AuditUnavailable):
            self.redact([])
        self.assertEqual(self.store.deleted, set())
        self.assertEqual(audit.verify_practice(self.practice), 1)

    def test_wrong_patient_value_or_incomplete_preview_is_refused(self):
        _, patient_ref = self.record(PATIENT, "synthetic patient value")
        _, guarantor_ref = self.record(GUARANTOR, "synthetic guarantor value")
        for proposed in ([], [guarantor_ref], [patient_ref, guarantor_ref]):
            with self.assertRaises(audit.AuditUnavailable):
                self.redact(proposed)
            self.assertEqual(self.store.deleted, set())
            self.assertEqual(self.store.pending, {})

    def test_surviving_role_blocks_removal_receipt(self):
        _, ref = self.record(PATIENT, "synthetic retained patient")
        self.store.records["Registry Patient Role", PATIENT] = {"name": PATIENT, "practice": self.practice}
        with self.assertRaises(audit.AuditUnavailable):
            self.redact([ref])
        self.assertEqual(self.store.deleted, set())

    def test_rollback_keeps_role_value_and_cipher_key(self):
        _, ref = self.record(PATIENT, "synthetic value retained after a failed command")
        self.store.records["Registry Patient Role", PATIENT] = {"name": PATIENT, "practice": self.practice}
        self.store.db.delete("Registry Patient Role", {"name": PATIENT, "practice": self.practice})
        self.redact([ref])
        self.store.rollback()
        self.assertEqual(audit.verify_practice(self.practice), 1)
        self.assertIn(("Registry Patient Role", PATIENT), self.store.records)
        self.assertEqual(audit._decrypt_value(self.practice, ref),
                         {"value": "synthetic value retained after a failed command"})

    def test_verifier_rejects_resurrected_ciphertext_or_key(self):
        _, ref = self.record(PATIENT, "synthetic erased value")
        old_rows = {key: deepcopy(self.store.records[key])
                    for key in (("Registry Audit Value", ref["value_id"]), ("Registry Audit Key", ref["value_id"]))}
        self.redact([ref])
        audit.commit_and_anchor(self.practice)
        for key, row in old_rows.items():
            self.store.records[key] = row
            with self.assertRaises(audit.AuditUnavailable):
                audit.verify_practice(self.practice)
            self.store.records.pop(key)
        self.assertEqual(audit.verify_practice(self.practice), 3)

    def test_redaction_without_its_tombstone_cannot_commit(self):
        _, ref = self.record(PATIENT, "synthetic erased value")
        receipt = self.redact([ref])
        self.store.pending.pop(("Registry Audit Event", receipt["tombstone_id"]))
        with self.assertRaises(audit.AuditUnavailable):
            audit.commit_and_anchor(self.practice)
        self.assertEqual(self.store.commits, 1)

    def test_verifier_rejects_resurrected_patient_role_even_without_its_values(self):
        _, ref = self.record(PATIENT, "synthetic erased value")
        self.redact([ref])
        audit.commit_and_anchor(self.practice)
        self.store.records["Registry Patient Role", PATIENT] = {"name": PATIENT, "practice": self.practice}
        with self.assertRaises(audit.AuditUnavailable):
            audit.verify_practice(self.practice)

    def test_even_a_signed_redaction_with_the_wrong_commitment_is_refused(self):
        _, ref = self.record(PATIENT, "synthetic erased value")
        receipt = self.redact([ref])
        proof = self.store.pending["Registry Audit Event", receipt["redaction_id"]]
        metadata = json.loads(proof["metadata"])
        metadata["redactions"][0]["commitment"] = "0" * 64
        proof["metadata"] = audit._json(metadata)
        proof["event_mac"] = audit._digest(audit._master_key(), "audit-event", metadata)
        tombstone = self.store.pending["Registry Audit Event", receipt["tombstone_id"]]
        metadata = json.loads(tombstone["metadata"])
        metadata["previous_digest"] = proof["event_mac"]
        tombstone["metadata"] = audit._json(metadata)
        tombstone["event_mac"] = audit._digest(audit._master_key(), "audit-event", metadata)
        with self.assertRaises(audit.AuditUnavailable):
            audit.commit_and_anchor(self.practice)
        self.assertEqual(self.store.commits, 1)

    def test_restore_record_survives_an_older_snapshot_and_needs_durable_publication(self):
        _, ref = self.record(PATIENT, "synthetic patient-only data")
        earlier = deepcopy(self.store.records)
        rows = [["Registry Contact Version", f"synthetic-removed-contact-{index}"] for index in range(100)]
        receipt = audit.redact_removed_patient(
            self.actor, PATIENT, expected_values=[ref["value_id"]], request_id="synthetic-removal-request",
            removed_rows=rows, removal_scope={"removed": ["patient_role"], "retained": []},
            receipt_office=self.actor.office_id,
        )
        with patch.object(audit, "_append_checkpoint", side_effect=OSError):
            with self.assertRaises(audit.AuditOutcomeIndeterminate):
                audit.commit_and_anchor(self.practice)
        with self.assertRaises(audit.AuditUnavailable):
            audit.removal_record(self.practice, receipt["tombstone_id"])
        audit.commit_and_anchor(self.practice)
        self.assertEqual(audit.verify_practice(self.practice), 3)
        record = audit.removal_record(self.practice, receipt["tombstone_id"])
        self.assertEqual(record["tombstone"]["removed_rows"], rows)
        self.assertNotIn("synthetic patient-only data", json.dumps(record))
        self.store.records = earlier
        self.assertEqual(audit.removal_record(self.practice, receipt["tombstone_id"]), record)
        with self.assertRaises(audit.AuditUnavailable):
            audit.verify_practice(self.practice)
