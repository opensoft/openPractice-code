"""Test the owner-local audit chain without network or a Frappe site."""

import json
import os
from importlib.util import find_spec
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase, skipUnless
from unittest.mock import Mock, patch

from open_practice.registry.context import RegistryActor

with patch.dict("sys.modules", {"frappe": Mock()}):
    from open_practice.registry import audit


class TransactionStore:
    """Small transaction double. The independent anchor is a real file."""

    def __init__(self, anchor_dir):
        self.conf = {
            "registry_audit_key": "a1" * 32,
            "registry_audit_anchor_dir": anchor_dir,
        }
        self.records = {}
        self.db = Mock()
        self.db.get_value.side_effect = self.get_value
        self.db.get_values.side_effect = self.get_values
        self.db.commit.side_effect = self.commit
        self.commits = 0
        self.pending = {}

    def get_value(self, doctype, name, fields, **kwargs):
        if doctype == "Registry Practice":
            return name
        row = self.pending.get((doctype, name), self.records.get((doctype, name)))
        if row is None:
            return None
        if isinstance(fields, str):
            return row[fields]
        return {field: row[field] for field in fields}

    def get_all(self, doctype, *, filters, fields, order_by=None, limit_page_length=0):
        rows = [
            row for (kind, _), row in (self.records | self.pending).items()
            if kind == doctype and self.matches(row, filters)
        ]
        rows.sort(key=lambda row: row.get("sequence", 0), reverse=order_by == "sequence desc")
        if limit_page_length:
            rows = rows[:limit_page_length]
        return [{field: row[field] for field in fields} for row in rows]

    def get_values(self, doctype, *, filters, fieldname, as_dict, order_by, limit, for_update):
        if not as_dict or not for_update:
            raise AssertionError("Audit reads require current committed rows under the practice lock.")
        return self.get_all(
            doctype, filters=filters, fields=fieldname, order_by=order_by, limit_page_length=limit
        )

    @staticmethod
    def matches(row, filters):
        for field, expected in filters.items():
            if isinstance(expected, list):
                operator, bound = expected
                if operator == "in" and row[field] in bound:
                    continue
                if operator != ">" or not row[field] > bound:
                    return False
            elif row[field] != expected:
                return False
        return True

    def get_doc(self, values):
        def insert(*, ignore_permissions, set_name):
            self.pending[(values["doctype"], set_name)] = values | {"name": set_name}
            return SimpleNamespace(name=set_name)

        return SimpleNamespace(insert=insert)

    def commit(self):
        self.commits += 1
        self.records.update(self.pending)
        self.pending.clear()


class RegistryAuditTests(TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.actor = RegistryActor("synthetic-roster", "synthetic-party", "registrar",
                                   "synthetic-practice", "synthetic-office")
        self.practice = self.actor.practice_id
        self.store = TransactionStore(str(Path(directory.name).resolve()))
        override = patch.object(audit, "frappe", self.store)
        override.start()
        self.addCleanup(override.stop)
        audit.initialize_practice_anchor(self.practice)

    def portal(self, actor, action, *subjects):
        return audit.record_portal_response(
            actor, practice_id=self.practice, office_id=self.actor.office_id,
            action=action, subjects=list(subjects),
        )

    def viewer(self, kind):
        reference = "a" * 32 if kind in ("visit", "payment") else "b" * 64
        return audit.PortalViewer(self.practice, self.actor.office_id, reference, kind)

    def test_portal_preparation_records_exact_views_in_the_callers_transaction(self):
        cases = [
            (self.actor, "staff_list", ["first", "second"], "registrar"),
            (self.actor, "staff_detail", ["second"], "registrar"),
            (self.actor, "invitation", ["first"], "registrar"),
            (self.actor, "verification", ["first", "second"], "registrar"),
            (self.viewer("activation"), "record", ["first"], "portal_patient"),
            (self.viewer("activation"), "statement", ["first"], "portal_patient"),
            (self.viewer("activation"), "receipt", ["first"], "portal_patient"),
            (self.viewer("activation"), "calendar", ["first"], "portal_patient"),
            (self.viewer("visit"), "guest_visit", ["first"], "portal_guest"),
            (self.viewer("payment"), "guest_payment", ["first"], "portal_guest"),
            (self.viewer("membership"), "facility_roster", ["resident"], "portal_facility"),
        ]
        before = self.store.commits
        requests = set()
        for actor, action, subjects, role in cases:
            ref = self.portal(actor, action, *subjects)
            event = json.loads(self.store.pending["Registry Audit Event", ref]["metadata"])
            self.assertEqual(event["actor_id"], actor.roster_id)
            self.assertEqual(event["role"], role)
            self.assertEqual(event["practice_id"], self.practice)
            self.assertEqual(event["office_id"], self.actor.office_id)
            self.assertEqual(event["action"], "portal_" + action)
            self.assertEqual(event["source"], "patient_portal")
            self.assertEqual(event["reason_code"], "prepared")
            self.assertEqual(event["values"], {})
            self.assertEqual(event["subjects"], subjects)
            self.assertRegex(event["request_id"], r"^[0-9a-f]{32}$")
            requests.add(event["request_id"])
        self.assertEqual(len(requests), len(cases))
        self.assertEqual(self.store.commits, before)
        audit.commit_and_anchor(self.practice)
        self.assertEqual(audit.verify_practice(self.practice), len(cases))

    def test_portal_respects_the_current_practice_and_office(self):
        from dataclasses import replace

        for actor in (self.actor, self.viewer("activation")):
            for change in ({"office_id": None}, {"office_id": "other"}, {"practice_id": "other"}, {"roster_id": ""}):
                with self.subTest(change=change), self.assertRaises(audit.AuditUnavailable):
                    self.portal(replace(actor, **change), "staff_detail" if actor is self.actor else "record", "first")
        self.assertFalse(self.store.pending)

    def test_portal_uses_the_correct_journal_source_for_each_role(self):
        for viewer, action in (
            (self.actor, "record"), (self.actor, "unknown"),
            (self.viewer("activation"), "invitation"), (self.viewer("visit"), "guest_payment"),
            (self.viewer("payment"), "guest_visit"), (self.viewer("membership"), "record"),
            (audit.ChargeIntake(self.practice, self.actor.office_id, "operator"), "staff_detail"),
        ):
            with self.subTest(action=action), self.assertRaises(audit.AuditUnavailable):
                self.portal(viewer, action, "first")
        self.assertFalse(self.store.pending)

    def test_portal_rejects_ambiguous_subjects_before_preparing_a_response(self):
        for action, subjects in (("staff_list", []), ("verification", ["first", "first"]),
                                 ("staff_detail", ["first", "second"]), ("invitation", [""]),
                                 ("statement", ["first", "second"]), ("guest_visit", ["first", "second"])):
            viewer = {"statement": self.viewer("activation"), "guest_visit": self.viewer("visit")}.get(action, self.actor)
            with self.subTest(action=action), self.assertRaises(audit.AuditUnavailable):
                self.portal(viewer, action, *subjects)
        self.assertFalse(self.store.pending)

    def test_portal_requires_references_for_the_correct_viewer_kind(self):
        from dataclasses import replace

        for actor, action in (
            (replace(self.viewer("activation"), roster_id="raw input"), "record"),
            (replace(self.viewer("membership"), roster_id="a" * 32), "facility_roster"),
            (replace(self.viewer("visit"), roster_id="b" * 64), "guest_visit"),
            (replace(self.viewer("activation"), kind="staff"), "staff_detail"),
            (replace(self.actor, role="portal_patient"), "invitation"),
        ):
            with self.subTest(action=action), self.assertRaises(audit.AuditUnavailable):
                self.portal(actor, action, "first")
        self.assertFalse(self.store.pending)

    def test_portal_lost_practice_lock_prevents_an_event(self):
        self.store.db.get_value.side_effect = None
        self.store.db.get_value.return_value = None
        with self.assertRaises(audit.AuditUnavailable):
            self.portal(self.actor, "staff_detail", "first")
        self.store.db.get_value.assert_called_with("Registry Practice", self.practice, "name", for_update=True)
        self.assertFalse(self.store.pending)

    def test_history_follows_audit_order_even_when_the_clock_moves_back(self):
        def event(ref, operation, reason, timestamp):
            audit_id = audit.record_event(
                self.actor, action=operation, request_id="synthetic-request",
                subjects=[ref, "patient", "party"], reason_code=reason,
            )
            return SimpleNamespace(name=ref, operation=operation, reason_code=reason, audit_ref=audit_id,
                                   creation=timestamp, effective_on="2025-02-18")

        first = event("inactive", "deactivate_patient", "deceased", "10:12:03")
        second = event("restored", "reactivate_patient", None, "10:12:01")
        audit.commit_and_anchor(self.practice)
        self.assertEqual(audit.lifecycle_in_order(self.practice, "patient", [second, first]), [first, second])
        for practice, patient, rows in ((self.practice, "other", [first]), ("wrong", "patient", [first]),
                                         (self.practice, "patient", [first, first])):
            with self.assertRaises(audit.AuditUnavailable):
                audit.lifecycle_in_order(practice, patient, rows)
        self.store.records["Registry Audit Event", first.audit_ref]["sequence"] += 5
        with self.assertRaises(audit.AuditUnavailable):
            audit.lifecycle_in_order(self.practice, "patient", [first, second])

    def record(self, *, before=None, after=None):
        return audit.record_event(
            self.actor, action="update_patient", request_id="synthetic-request",
            subjects=["synthetic-patient"], before=before, after=after, reason_code="correction",
        )

    @skipUnless(find_spec("cryptography"), "Cryptography is exercised on the Frappe bench.")
    def test_mounted_key_preserves_the_existing_audit_chain(self):
        key = self.store.conf["registry_audit_key"]
        location = Path(self.store.conf["registry_audit_anchor_dir"]) / "mounted.key"
        location.write_text(key + "\n", encoding="ascii")
        location.chmod(0o400)
        initial_path = audit._anchor_path(self.practice)
        self.store.conf.update({"registry_audit_key_file": str(location), "registry_audit_key": "b2" * 32})
        self.assertEqual(audit.verify_audit_configuration(), {
            "key_source": "mounted_file", "anchor_access": "private_writable",
        })
        self.assertEqual(audit._anchor_path(self.practice), initial_path)
        event_id = self.record(after={"value": "synthetic sealed audit value"})
        audit.commit_and_anchor(self.practice)
        metadata = json.loads(self.store.records["Registry Audit Event", event_id]["metadata"])
        self.store.conf.pop("registry_audit_key_file")
        self.store.conf["registry_audit_key"] = key
        self.assertEqual(audit.verify_practice(self.practice), 1)
        self.assertEqual(audit._decrypt_value(self.practice, metadata["values"]["after"]), {
            "value": "synthetic sealed audit value",
        })

    def test_mounted_key_does_not_fall_back_if_unavailable(self):
        root = Path(self.store.conf["registry_audit_anchor_dir"])
        malformed = root / "bad.key"
        malformed.write_text("malformed", encoding="ascii")
        malformed.chmod(0o400)
        for location in (root, root / "missing.key", Path("relative.key"), malformed):
            with self.subTest(location=location), patch.dict(self.store.conf, {"registry_audit_key_file": str(location)}):
                with self.assertRaisesRegex(audit.AuditUnavailable, "^Registry audit key is unavailable\\.$"):
                    audit.verify_audit_configuration()

    @skipUnless(os.name == "posix", "Unix file ownership and permissions are enforced on the bench.")
    def test_mounted_key_checks_the_target_file_mode(self):
        root = Path(self.store.conf["registry_audit_anchor_dir"])
        secret = root / "provider-key"
        secret.write_text(self.store.conf["registry_audit_key"], encoding="ascii")
        mounted = root / "mounted.key"
        mounted.symlink_to(secret)
        self.store.conf["registry_audit_key_file"] = str(mounted)
        secret.chmod(0o440)
        self.assertEqual(audit.verify_audit_configuration()["key_source"], "mounted_file")
        for mode in (0o444, 0o460):
            secret.chmod(mode)
            with self.subTest(mode=mode), self.assertRaises(audit.AuditUnavailable):
                audit.verify_audit_configuration()

    @skipUnless(find_spec("cryptography"), "Cryptography is exercised on the Frappe bench.")
    def test_scoped_evidence_checks_original_actor_and_role_in_signed_metadata(self):
        data = {"proposed_action": "synthetic"}
        item = SimpleNamespace(name="review", practice=self.practice, office=self.actor.office_id,
                               patient="patient", subject_party=self.actor.party_id,
                               proposer_roster=self.actor.roster_id, proposer_role=self.actor.role)
        item.proposal_event = audit.record_event(
            self.actor, action="open_own_record", request_id="open",
            subjects=[item.name, item.patient, item.subject_party], after=data,
        )
        audit.commit_and_anchor(self.practice)
        self.assertEqual(audit.read_own_proposal(item), (data, self.actor.office_id))
        with patch.object(audit, "_decrypt_value", side_effect=AssertionError("queue must not decrypt")):
            self.assertEqual(audit.own_review_offices(self.practice, [item]), {"review": self.actor.office_id})
        for field in ("proposer_roster", "proposer_role", "office", "patient"):
            changed = SimpleNamespace(**{**vars(item), field: "other"})
            with self.subTest(field=field), self.assertRaisesRegex(audit.AuditUnavailable, "authority"):
                audit.read_own_proposal(changed)

    @skipUnless(find_spec("cryptography"), "Cryptography is exercised on the Frappe bench.")
    def test_values_are_sealed_separately_with_attribution(self):
        before = {"display": "synthetic prior value"}
        after = {"display": "synthetic corrected value"}
        event_id = self.record(before=before, after=after)
        self.assertEqual(self.store.commits, 0)
        audit.commit_and_anchor(self.practice)
        event = self.store.records["Registry Audit Event", event_id]
        metadata = json.loads(event["metadata"])
        self.assertEqual(metadata["actor_id"], self.actor.roster_id)
        self.assertEqual(metadata["role"], self.actor.role)
        self.assertEqual(metadata["office_id"], self.actor.office_id)
        self.assertEqual(metadata["subjects"], ["synthetic-patient"])
        self.assertEqual(metadata["reason_code"], "correction")
        self.assertEqual(audit.verify_practice(self.practice), 1)
        self.assertEqual(audit._decrypt_value(self.practice, metadata["values"]["before"]), before)
        self.assertEqual(audit._decrypt_value(self.practice, metadata["values"]["after"]), after)
        self.assertNotIn(before["display"], repr(self.store.records))
        self.assertNotIn(after["display"], repr(self.store.records))
        self.assertNotIn(after["display"], audit._anchor_path(self.practice).read_text())

    def test_chain_rejects_edited_event_or_truncated_database(self):
        first = self.record()
        audit.commit_and_anchor(self.practice)
        second = self.record()
        audit.commit_and_anchor(self.practice)
        self.assertEqual(audit.verify_practice(self.practice), 2)
        event = self.store.records["Registry Audit Event", first]
        original = event["metadata"]
        event["metadata"] = original.replace("registrar", "fake")
        with self.assertRaises(audit.AuditUnavailable):
            audit.verify_practice(self.practice)
        event["metadata"] = original
        self.store.records.pop(("Registry Audit Event", second))
        with self.assertRaises(audit.AuditUnavailable):
            audit.verify_practice(self.practice)

    @skipUnless(find_spec("cryptography"), "Cryptography is exercised on the Frappe bench.")
    def test_verifier_rejects_missing_key(self):
        event_id = self.record(after={"display": "synthetic value"})
        audit.commit_and_anchor(self.practice)
        event = self.store.records["Registry Audit Event", event_id]
        ref = json.loads(event["metadata"])["values"]["after"]
        self.store.records.pop(("Registry Audit Key", ref["value_id"]))
        with self.assertRaises(audit.AuditUnavailable):
            audit.verify_practice(self.practice)

    def test_missing_independent_anchor_prevents_commit(self):
        self.record()
        audit._anchor_path(self.practice).unlink()
        with self.assertRaises(audit.AuditUnavailable):
            audit.commit_and_anchor(self.practice)
        self.assertEqual(self.store.commits, 0)

    def test_publish_failure_after_commit_remains_indeterminate_until_reconciled(self):
        self.record()
        with patch.object(audit, "_append_checkpoint", side_effect=OSError):
            with self.assertRaises(audit.AuditOutcomeIndeterminate):
                audit.commit_and_anchor(self.practice)
        self.assertEqual(self.store.commits, 1)
        with self.assertRaises(audit.AuditUnavailable):
            audit.verify_practice(self.practice)
        audit.commit_and_anchor(self.practice)
        self.assertEqual(audit.verify_practice(self.practice), 1)

    def test_chain_uses_locking_current_reads(self):
        self.record()
        audit.commit_and_anchor(self.practice)
        self.store.db.get_values.assert_called()
        self.assertTrue(all(call.kwargs["for_update"] for call in self.store.db.get_values.call_args_list))

    def test_uncertain_sql_commit_never_reports_success_or_definite_rollback(self):
        self.record()
        with patch.object(self.store.db, "commit", side_effect=OSError):
            with self.assertRaises(audit.AuditOutcomeIndeterminate):
                audit.commit_and_anchor(self.practice)
