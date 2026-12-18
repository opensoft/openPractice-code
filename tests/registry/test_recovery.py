"""Earlier snapshots must honor the separately published patient removal."""

from copy import deepcopy
from contextlib import nullcontext
import json
from pathlib import Path
import sys
from subprocess import DEVNULL, PIPE
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

from test_redaction import GUARANTOR, PATIENT, RedactionStore, audit
from open_practice.registry.context import RegistryActor
from open_practice.registry import privacy

with patch.dict("sys.modules", {"frappe": Mock()}):
    from open_practice.registry import protective_effects, recovery


GRANT = "synthetic-revoked-grant"
BINDING = "synthetic-revoked-roster"
WORK = "b" * 64


class DatabaseBackupVerificationTests(TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.archive = Path(folder.name).resolve() / "synthetic-enc.sql.gz"
        self.archive.write_bytes(b"synthetic backup fixture")
        self.secret = "a" * 64
        self.site = SimpleNamespace(
            conf={"backup_encryption_key": self.secret},
            local=SimpleNamespace(request=None, job=None),
            get_system_settings=Mock(return_value=1),
        )
        self.enterContext(patch.object(recovery, "frappe", self.site))

    def test_preflight_requires_native_encryption_and_compatible_key(self):
        self.assertEqual(recovery.check_database_backup_settings(), {"encryption": "configured"})
        self.site.get_system_settings.return_value = 0
        with self.assertRaises(recovery.RecoveryUnavailable):
            recovery.check_database_backup_settings()
        self.site.get_system_settings.return_value = 1
        for value in (None, "", "-" + self.secret, self.secret + " space", self.secret + "\n"):
            self.site.conf["backup_encryption_key"] = value
            with self.subTest(value_type=type(value).__name__), self.assertRaises(recovery.RecoveryUnavailable):
                recovery.check_database_backup_settings()

    def test_verification_requires_authenticated_aes_and_emits_only_status(self):
        good = b"[GNUPG:] DECRYPTION_INFO 2 9 0\n[GNUPG:] DECRYPTION_OKAY\n[GNUPG:] GOODMDC\n"
        with patch.object(recovery, "run", return_value=SimpleNamespace(returncode=0, stderr=good)) as gpg:
            self.assertEqual(recovery.verify_database_backup_encryption(str(self.archive)),
                             {"encryption": "verified"})
            args = gpg.call_args.args[0]
            self.assertIn("--passphrase-fd", args)
            self.assertNotIn(self.secret, args)
            self.assertEqual(gpg.call_args.kwargs["input"], (self.secret + "\n").encode())
            self.assertEqual(gpg.call_args.kwargs["stdout"], DEVNULL)
            self.assertEqual(gpg.call_args.kwargs["stderr"], PIPE)
            for returncode, status in ((1, good), (0, good.replace(b"GOODMDC", b"NOMDC")),
                                       (0, good.replace(b"2 9 0", b"2 3 0")), (0, b"")):
                gpg.return_value = SimpleNamespace(returncode=returncode, stderr=status)
                with self.subTest(returncode=returncode, status=status), self.assertRaises(recovery.RecoveryUnavailable):
                    recovery.verify_database_backup_encryption(str(self.archive))

    def test_offline_commands_reject_http_and_jobs(self):
        for attr in ("request", "job"):
            with patch.object(self.site.local, attr, object()):
                with self.assertRaises(recovery.RecoveryUnavailable):
                    recovery.check_database_backup_settings()
                with self.assertRaises(recovery.RecoveryUnavailable):
                    recovery.verify_database_backup_encryption(str(self.archive))


class RestoredStore(RedactionStore):
    def get_value(self, doctype, name, fields, **kwargs):
        if isinstance(name, dict):
            for (kind, record_id), row in (self.records | self.pending).items():
                if kind == doctype and (kind, record_id) not in self.deleted and self.matches(row, name):
                    return self.get_value(doctype, record_id, fields, **kwargs)
            return None
        value = super().get_value(doctype, name, fields, **kwargs)
        return Row(value) if isinstance(value, dict) and kwargs.get("as_dict") else value

    def delete(self, doctype, filters):
        if self.get_value(doctype, filters, "name") is not None:
            self.deleted.add((doctype, filters["name"]))

    def set_value(self, doctype, name, values):
        coordinate = (doctype, name)
        row = self.pending.get(coordinate, self.records.get(coordinate))
        self.pending[coordinate] = {**row, **values}


class Row(dict):
    __getattr__ = dict.__getitem__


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
        self.store.db.set_value.side_effect = self.store.set_value
        for module in (protective_effects, recovery):
            module_name = module.__name__
            previous_module = sys.modules.get(module_name)
            sys.modules[module_name] = module
            if previous_module is None:
                self.addCleanup(sys.modules.pop, module_name)
            else:
                self.addCleanup(sys.modules.__setitem__, module_name, previous_module)
        for module in (audit, protective_effects, recovery):
            override = patch.object(module, "frappe", self.store)
            override.start()
            self.addCleanup(override.stop)
        for module in (recovery, protective_effects):
            shared_audit = patch.object(module, "audit", audit)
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

    def prepare_protective_snapshot(self, *, previously_reviewed=False):
        self.store.conf["registry_recovery_quarantine"] = 0
        patient = {"practice_id": self.practice, "patient_id": PATIENT, "party_id": GUARANTOR,
                   "office_id": self.actor.office_id, "active": True}
        base = {"practice": self.practice}
        records = [
            ("Registry Office", self.actor.office_id, {**base, "active": 1}),
            ("Registry Patient Role", PATIENT, {**base, "party": GUARANTOR, "office": self.actor.office_id}),
            ("Registry Party", GUARANTOR, base),
            ("Registry Roster Binding", BINDING, {**base, "user": "synthetic-revoked@registry.test",
                                                  "party_id": "target-party", "active": 1, "actor_kind": "human"}),
            ("Registry Roster Binding", self.actor.roster_id, {**base, "user": "synthetic-operator@registry.test",
                                                              "party_id": self.actor.party_id, "active": 1,
                                                              "actor_kind": "human"}),
            ("Registry Staff Grant", GRANT, {"roster_binding": BINDING, "active": 1, "role": "registrar",
                                             "capability": "patient.read", "office": self.actor.office_id}),
        ]
        if previously_reviewed:
            records.append((privacy.HOLD, WORK, {
                **base, "patient": PATIENT, "office": self.actor.office_id, "recipient_party": GUARANTOR,
                "relationship_ref": None, "owner_roster": self.actor.roster_id, "role_kind": "patient",
                "channel_kind": "email", "opened_on": "2026-01-10", "intent_digest": "c" * 64,
                "state": "Reviewed", "reviewed_channel": "email", "review_digest": "d" * 64,
            }))
        self.store.records.update({(kind, name): {**row, "name": name} for kind, name, row in records})
        snapshot = deepcopy(self.store.records)
        protective_effects.revoke_grant(self.practice, GRANT, operator_roster=self.actor.roster_id)
        tokens = Mock()
        tokens.fingerprint.side_effect = lambda domain, _: WORK if domain == "contact-hold" else "c" * 64
        with patch.dict("sys.modules", {"frappe": self.store}), patch(
            "open_practice.registry.audit", audit,
        ), patch.object(privacy, "_evaluate", return_value=(GUARANTOR, None, None, [PATIENT, GUARANTOR])):
            result = privacy.resolve(patient, self.actor, role="patient", channel="email",
                                     contact_ref="synthetic-transport-contact", day="2026-01-11",
                                     request_id="synthetic-contact-request", tokens=tokens)
        self.assertEqual(result, {"status": "held", "work_id": WORK})
        audit.commit_and_anchor(self.practice)
        sequence, digest = audit.verified_checkpoint(self.practice)
        self.store.records = snapshot
        self.store.conf["registry_recovery_quarantine"] = 1
        return {"expected_sequence": sequence, "expected_digest": digest}

    def test_restores_named_revocation_and_held_delivery_without_field_values(self):
        expected = self.prepare_protective_snapshot()
        anchored = audit._anchor_path(self.practice).read_bytes()
        self.assertNotIn(b"synthetic-revoked@registry.test", anchored)
        self.assertNotIn(b"synthetic-transport-contact", anchored)
        self.assertNotIn(self.store.conf["registry_audit_key"].encode(), anchored)
        result = recovery.replay_registry(self.practice, **expected)
        self.assertEqual(len(result["replayed_protections"]), 2)
        self.assertEqual(self.store.records["Registry Staff Grant", GRANT]["active"], 0)
        self.assertEqual(self.store.records[privacy.HOLD, WORK]["state"], "Open")
        self.assertEqual(audit.verified_checkpoint(self.practice), (result["sequence"], result["digest"]))
        self.assertEqual(recovery.replay_registry(self.practice, **expected)["replayed_protections"], [])
        self.assertEqual(audit._anchor_path(self.practice).read_bytes(), anchored)
        with self.assertRaises(recovery.RecoveryUnavailable):
            recovery.require_serving()

    def test_replay_clears_stale_delivery_approval(self):
        expected = self.prepare_protective_snapshot(previously_reviewed=True)
        recovery.replay_registry(self.practice, **expected)
        hold = self.store.records[privacy.HOLD, WORK]
        self.assertEqual((hold["state"], hold["reviewed_channel"], hold["review_digest"]), ("Open", None, None))
        hold["state"] = "Reviewed"
        with self.assertRaises(recovery.RecoveryUnavailable):
            recovery.replay_registry(self.practice, **expected)

    def test_wrong_patient_scope_rolls_back_an_already_applied_revocation(self):
        expected = self.prepare_protective_snapshot()
        self.store.records["Registry Patient Role", PATIENT]["office"] = "synthetic-other-office"
        before = deepcopy(self.store.records)
        with self.assertRaises(recovery.RecoveryUnavailable):
            recovery.replay_registry(self.practice, **expected)
        self.assertEqual(self.store.records, before)
        self.assertEqual(self.store.pending, {})

    def test_signed_work_checkpoint_rejects_stale_split_charge_and_dispatch_rows(self):
        records = {
            ("Registry Pair Protection", "synthetic-split-pair"): {
                "state": "open", "charge_state": "held", "party_a": "party-first", "party_b": "party-second",
                "split_review": "synthetic-split-review", "signer": None, "decision_event": None, "decision_digest": None,
            },
            ("Registry Charge Reconciliation", "synthetic-charge-work"): {
                "patient_a": PATIENT, "patient_b": GUARANTOR, "service_on": "2025-04-17",
                "fact_ref": "synthetic-secret-source-ref", "kind": "same_date", "owner_roster": self.actor.roster_id,
                "state": "held", "filing_on": "2026-04-17", "escalated_on": None, "audit_event": "synthetic-charge-origin",
            },
            ("Registry Owner Notice Work", "synthetic-notice-work"): {
                "review": "synthetic-owner-review", "recipient_party": GUARANTOR, "owner_roster": self.actor.roster_id,
                "status": "delivery_indeterminate", "notice_event": "synthetic-notice-origin", "due_at": "2026-04-17 09:22:34",
                "attempt_id": "synthetic-notice-attempt", "dispatch_event": "synthetic-dispatch-event",
            },
        }
        self.store.records.update({
            key: {**data, "practice": self.practice, "name": key[1]} for key, data in records.items()
        })
        audit.record_held_work(self.actor, records, request_id="synthetic-recovery-checkpoint")
        audit.commit_and_anchor(self.practice)
        sequence, digest = audit.verified_checkpoint(self.practice)
        point = {"expected_sequence": sequence, "expected_digest": digest}
        self.store.records["Registry Practice", self.practice] = {"name": self.practice}
        expected = {self.practice: point}
        journal = audit._anchor_path(self.practice).read_bytes()
        for value in (b"2025-04-17", b"synthetic-secret-source-ref", b"synthetic-notice-attempt"):
            self.assertNotIn(value, journal)
        for key, field, stale in [
            (("Registry Pair Protection", "synthetic-split-pair"), "charge_state", "released"),
            (("Registry Charge Reconciliation", "synthetic-charge-work"), "state", "return_for_finalization"),
            (("Registry Owner Notice Work", "synthetic-notice-work"), "status", "ready_for_delivery"),
        ]:
            with self.subTest(doctype=key[0]):
                row = self.store.records[key]
                current = row[field]
                row[field] = stale
                with self.assertRaises(recovery.RecoveryUnavailable):
                    recovery.verify_recovery_ready(expected)
                self.assertEqual(row[field], stale)
                row[field] = current
        self.assertEqual(recovery.replay_registry(self.practice, **point)["replayed_protections"], [])
        self.assertEqual(recovery.verify_recovery_ready(expected), {"verified_practices": 1})
        self.store.records["Registry Practice", "synthetic-second-practice"] = {"name": "synthetic-second-practice"}
        with self.assertRaises(recovery.RecoveryUnavailable):
            recovery.verify_recovery_ready(expected)
        self.assertEqual(self.store.conf["registry_recovery_quarantine"], 1)

    def test_pre_charge_snapshot_needs_the_protected_database_advance(self):
        previous = deepcopy(self.store.records)
        key = ("Registry Charge Reconciliation", "synthetic-charge-work")
        source = self.audited_value(PATIENT, "synthetic protected charge date")
        self.store.records[key] = {
            "practice": self.practice, "name": key[1], "patient_a": PATIENT, "patient_b": GUARANTOR,
            "service_on": "2025-04-17", "fact_ref": None, "kind": "same_date", "owner_roster": self.actor.roster_id,
            "state": "held", "filing_on": "2026-04-17", "escalated_on": None, "audit_event": source["value_id"],
        }
        audit.record_held_work(self.actor, [key], request_id="synthetic-charge-checkpoint")
        audit.commit_and_anchor(self.practice)
        source_database = deepcopy(self.store.records)
        sequence, digest = audit.verified_checkpoint(self.practice)
        point = {"expected_sequence": sequence, "expected_digest": digest}
        self.store.records = previous
        with self.assertRaisesRegex(recovery.RecoveryUnavailable, "do not cover the restored audit sequence"):
            recovery.replay_registry(self.practice, **point)
        self.assertEqual(self.store.records, previous)
        self.store.records = source_database
        self.assertEqual(recovery.replay_registry(self.practice, **point)["replayed_protections"], [])
        self.assertEqual(self.store.records[key]["state"], "held")

    def test_legacy_inventory_must_be_signed_at_the_source_before_recovery_can_pass(self):
        self.store.records["Registry Practice", self.practice] = {"name": self.practice}
        self.store.records["Registry Roster Binding", self.actor.roster_id] = {
            "name": self.actor.roster_id, "practice": self.practice, "party_id": self.actor.party_id,
            "active": 1, "actor_kind": "human",
        }
        key = ("Registry Owner Notice Work", "legacy-notice")
        self.store.records[key] = {
            "name": key[1], "practice": self.practice, "review": "legacy-review", "recipient_party": GUARANTOR,
            "owner_roster": self.actor.roster_id, "status": "delivery_indeterminate", "notice_event": "legacy-source",
            "due_at": "2025-10-19 10:00:00", "attempt_id": "legacy-private-attempt", "dispatch_event": "legacy-dispatch",
        }
        sequence, digest = audit.verified_checkpoint(self.practice)
        before = {"expected_sequence": sequence, "expected_digest": digest}
        with self.assertRaisesRegex(recovery.RecoveryUnavailable, "work inventory"):
            recovery.verify_recovery_ready({self.practice: before})
        with self.assertRaises(recovery.RecoveryUnavailable):
            recovery.capture_legacy_inventory(self.practice, operator_roster=self.actor.roster_id, **before)

        self.store.conf["registry_recovery_quarantine"] = 0
        with self.assertRaises(recovery.RecoveryUnavailable):
            recovery.capture_legacy_inventory(self.practice, operator_roster="different-practice", **before)
        with self.assertRaises(recovery.RecoveryUnavailable):
            recovery.capture_legacy_inventory(self.practice, operator_roster=self.actor.roster_id,
                                              **{**before, "expected_digest": "e" * 64})
        with patch.object(audit, "_append_checkpoint", side_effect=OSError):
            with self.assertRaises(audit.AuditOutcomeIndeterminate):
                recovery.capture_legacy_inventory(self.practice, operator_roster=self.actor.roster_id, **before)
        after = recovery.capture_legacy_inventory(self.practice, operator_roster=self.actor.roster_id, **before)
        self.assertEqual(after["expected_sequence"], sequence + 1)
        self.assertEqual(recovery.capture_legacy_inventory(self.practice, operator_roster=self.actor.roster_id, **before),
                         after)
        journal = audit._anchor_path(self.practice).read_bytes()
        self.assertNotIn(b"legacy-private-attempt", journal)
        self.assertNotIn(b"2025-10-19", journal)

        self.store.records[key]["status"] = "ready_for_delivery"
        with self.assertRaises(recovery.RecoveryUnavailable):
            recovery.capture_legacy_inventory(self.practice, operator_roster=self.actor.roster_id, **after)
        self.store.records[key]["status"] = "delivery_indeterminate"
        self.store.conf["registry_recovery_quarantine"] = 1
        self.assertEqual(recovery.verify_recovery_ready({self.practice: after}), {"verified_practices": 1})
        injected = ("Registry Owner Notice Work", "unexpected-work")
        self.store.records[injected] = {**self.store.records[key], "name": injected[1]}
        with self.assertRaisesRegex(recovery.RecoveryUnavailable, "work inventory"):
            recovery.verify_recovery_ready({self.practice: after})

    def test_release_requires_complete_evidence_and_persists_a_site_bound_receipt(self):
        self.store.records["Registry Practice", self.practice] = {"name": self.practice}
        sequence, digest = audit.verified_checkpoint(self.practice)
        checkpoints = {self.practice: {"expected_sequence": sequence, "expected_digest": digest}}
        config = Path(self.store.conf["registry_audit_anchor_dir"]) / "site_config.json"
        other_config = {"db_name": "synthetic-database", "registry_recovery_quarantine": 1}
        config.write_text(json.dumps(other_config), encoding="utf-8")
        self.store.local.site = "synthetic-recovery.localhost"
        self.store.get_site_path = lambda name: str(config)
        locks = SimpleNamespace(filelock=lambda name: nullcontext())
        approval = "synthetic-recovery-approval"
        with patch.dict("sys.modules", {"frappe.utils.synchronization": locks}):
            with self.assertRaises(recovery.RecoveryUnavailable):
                recovery.release_recovery({}, approval_ref=approval)
            with self.assertRaises(recovery.RecoveryUnavailable):
                recovery.release_recovery(checkpoints, approval_ref="")
            with patch("open_practice.registry.recovery.os.replace", side_effect=OSError):
                with self.assertRaises(recovery.RecoveryUnavailable):
                    recovery.release_recovery(checkpoints, approval_ref=approval)
            self.assertEqual(json.loads(config.read_text(encoding="utf-8")), other_config)
            with self.assertRaises(recovery.RecoveryUnavailable):
                recovery.require_serving()
            self.assertEqual(recovery.release_recovery(checkpoints, approval_ref=approval),
                             {"verified_practices": 1, "approval_ref": approval})
        stored = json.loads(config.read_text(encoding="utf-8"))
        self.assertEqual(stored["db_name"], other_config["db_name"])
        self.assertEqual(stored["registry_recovery_quarantine"]["approval_ref"], approval)
        recovery.require_serving()
        self.store.conf["registry_recovery_quarantine"] = stored["registry_recovery_quarantine"]
        self.store.local.site = "different-recovery.localhost"
        with self.assertRaises(recovery.RecoveryUnavailable):
            recovery.require_serving()
        self.store.local.site = "synthetic-recovery.localhost"
        self.store.conf["registry_recovery_quarantine"]["verified_practices"] = 99
        with self.assertRaises(recovery.RecoveryUnavailable):
            recovery.require_serving()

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

