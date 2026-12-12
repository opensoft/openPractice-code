"""EB-10 offline rehearsal on the isolated 1.0 journal. Never enable a peer."""

from copy import deepcopy
import json
import os
import sqlite3
from unittest import TestCase, skipUnless
from unittest.mock import patch
from uuid import uuid4

from open_practice import mock_openchart as chart
from open_practice.ehr_contract import EhrRefusal, load_validator, require_version
from open_practice.registry.clinical_changes import CORRECT, ClinicalChanges
from clinical_changes_fixture import ClinicalJournal
import test_clinical_changes as linked
from clinical_compatibility_fixture import check_history, message_references


CANDIDATE = os.getenv("TEST_CLINICAL_FACTS_V2_SCHEMA")
CANDIDATE_SHA256 = "716d24015cb1a25455241f54681435ee1b79bad0bc028c3438e1710b4317da73"
MAX_VERSION = 9007199254740991


@skipUnless(linked.PATIENT and linked.CLINICAL and CANDIDATE, "requires the 1.0 pins and offline 2.0 schema")
class HistoricalFactTests(TestCase):
    def setUp(self):
        self.legacy = load_validator(linked.CLINICAL, linked.SCHEMA_SHA256)
        self.candidate = load_validator(CANDIDATE, CANDIDATE_SHA256)
        self.visit = linked.ClinicalChangeTests()
        self.addCleanup(self.visit.doCleanups)
        self.visit.setUp()

    def inspect(self, *pending):
        wire = tuple(json.dumps(item).encode("utf-8") for item in pending)
        return check_history(self.visit.changes, self.visit.key, self.legacy, self.candidate, wire)

    def facts(self):
        return self.visit.peer.read_facts(linked.REF, purpose="billing")

    def test_all_mock_visit_families_can_be_referenced_exactly(self):
        refs = [f"OC-MOCK-{prefix}{i:06d}" for prefix in ("", "FLU-") for i in range(1, 26)]
        refs += [chart.desk_encounter_reference(dict(
            stage="wrapped", location="clinic", mode="in-person", patient=f"demo-0{i}",
            day="2026-11-27", slot="10:15",
        )) for i in range(1, 5)]
        refs += [chart.registry_flu_encounter_reference(
            f"visit-{i:064x}", "2026-11-27", "10:15", f"BILLING-TEST-{i:06d}",
        ) for i in range(1, 26)]
        self.assertEqual(len(set(refs)), 79)
        for ref in refs:
            peer = chart.MockClinicalPeer(ref, True)
            response = peer.read_facts(ref, purpose="billing")
            notification = peer.final_notification()
            expected = {("Encounter", ref, 1), ("Condition", ref + "-DX-1", 1)}
            if ref.startswith("OC-MOCK-FLU-"):
                expected.add(("Procedure", ref + "-PX-1", 1))
            else:
                expected.add(("Condition", ref + "-DX-2", 1))
            link = peer.active_billing_session().link
            self.assertTrue(message_references(response, link, self.legacy, self.candidate) == expected)
            self.assertTrue(message_references(notification, link, self.legacy, self.candidate)
                            == {("Encounter", ref, 1)})

    def test_ended_link_and_prior_versions_survive_restart_and_later_withdrawal(self):
        v = self.visit
        original = self.facts()
        for number, charge in zip((MAX_VERSION - 1, MAX_VERSION), (linked.DRAFT, linked.SENT), strict=True):
            original["payload"]["procedures"][0]["version"] = number
            with patch.object(v.peer, "read_facts", return_value=original):
                v.stage(linked.case(charge))
        v.revoke()
        v.restart()
        with patch.object(v.peer, "read_facts", side_effect=AssertionError("Unexpected chart read")):
            history = self.inspect()
            self.assertEqual(len(history), 4)
            for version in (MAX_VERSION - 1, MAX_VERSION):
                target = linked.pointer(version=version)
                self.assertIn(("Procedure", target["id"], version), history)
                fresh = dict(v.notice, contract_version="2.0", message_id=str(uuid4()),
                             payload={"resource_refs": [target], "retraction_reason": "withdrawn"})
                self.assertTrue(self.candidate.is_valid(fresh))
                self.assertTrue(v.link.matches(fresh))
                self.assertTrue(json.loads(json.dumps(fresh))["payload"]["resource_refs"] == [target])
                with self.assertRaises(EhrRefusal) as denied:
                    v.receive(fresh)
                self.assertEqual(denied.exception.code, "unsupported_major_version")
            v.assert_clean()

    def test_superseded_link_blocks_incompatible_historical_version_but_retains_original_retry(self):
        v = self.visit
        original = self.facts()
        original["payload"]["procedures"][0]["version"] = MAX_VERSION + 1
        with patch.object(v.peer, "read_facts", return_value=original):
            v.stage()
        v.db.db.execute("UPDATE links SET state='superseded' WHERE link_id=?", (v.key,))
        v.restart()
        with self.assertRaises(EhrRefusal):
            self.inspect()
        v.assert_clean()
        v.notice["payload"]["resource_refs"] = [linked.pointer(version=MAX_VERSION + 1)]
        wire = json.dumps(v.notice).encode()
        before = v.channels[linked.CHANNEL]
        with patch.object(v.peer, "read_facts", side_effect=AssertionError("Unexpected chart read")):
            event = v.receive(v.notice)
            v.restart()
            self.assertEqual(v.receive(json.loads(wire)), event)
            self.assertEqual(len(v.work()), 1)
            self.assertEqual(v.channels[linked.CHANNEL], before)
            self.assertEqual(v.rows("SELECT version FROM facts WHERE guard IS NOT NULL"), [(MAX_VERSION + 1,)])
            with self.assertRaises(EhrRefusal):
                self.inspect()

    def test_pending_delivery_holds_even_with_an_empty_journal(self):
        for invalid in ({"id": ""}, {"id": " \t"}, {"version": MAX_VERSION + 1}):
            for field in ("resource_refs", "supersedes"):
                notice = deepcopy(self.visit.notice)
                notice["payload"][field] = [dict(linked.pointer(), **invalid)]
                self.assertTrue(self.legacy.is_valid(notice))
                with self.assertRaises(EhrRefusal):
                    self.inspect(notice)
        self.visit.assert_clean()

    def test_legacy_withdrawal_union_and_correction_predecessors(self):
        notice = deepcopy(self.visit.notice)
        prior = linked.pointer(version=1)
        current = linked.pointer(version=2)
        notice["payload"] = {"resource_refs": [current], "supersedes": [prior, prior]}
        original = deepcopy(notice)
        expected = {("Procedure", prior["id"], version) for version in (1, 2)}
        self.assertTrue(self.inspect(notice) == expected)
        self.assertTrue(notice == original)
        notice["message_type"] = CORRECT
        self.assertTrue(self.inspect(notice) == expected)
        for older in ([], [linked.pointer(suffix="-OTHER")], [current], None):
            notice["payload"] = {"resource_refs": [current]}
            if older is not None:
                notice["payload"]["supersedes"] = older
            self.assertTrue(self.legacy.is_valid(notice))
            with self.assertRaises(EhrRefusal):
                self.inspect(notice)

    def test_completed_read_includes_nested_predecessors_and_rejects_bad_associations(self):
        response = self.facts()
        item = response["payload"]["conditions"][0]
        item["version"] = 2
        item["supersedes"] = linked.pointer("Condition", "-DX-1")
        self.assertIn(("Condition", item["id"], 1), self.inspect(response))
        for bad in ({"encounter_ref": " "}, {"encounter_ref": "different"},
                    {"supersedes": linked.pointer(suffix="-OTHER")}, {"id": " "},
                    {"version": MAX_VERSION + 1}):
            invalid = deepcopy(response)
            invalid["payload"]["conditions"][0].update(bad)
            self.assertTrue(self.legacy.is_valid(invalid))
            with self.assertRaises(EhrRefusal):
                self.inspect(invalid)
        self.visit.assert_clean()

    def test_wrong_scope_digest_and_version_cannot_be_used_for_proof(self):
        with self.assertRaises(EhrRefusal):
            load_validator(CANDIDATE, linked.SCHEMA_SHA256)
        for changes in ({"link_id": str(uuid4())}, {"issuer": "other-test"}, {"contract_version": "2.0"}):
            with self.assertRaises(EhrRefusal):
                self.inspect(dict(self.visit.notice, **changes))
        with self.assertRaises(EhrRefusal):
            require_version("2.0")
        self.visit.assert_clean()

    def test_read_racing_final_snapshot_cannot_enter_unchecked(self):
        v = self.visit
        self.assertFalse(self.inspect())
        response = self.facts()
        response["payload"]["procedures"][0]["version"] = MAX_VERSION + 1
        other = ClinicalJournal(v.trial.path, v.trial.tokens, v.channels)
        self.addCleanup(other.db.close)
        other.db.execute("PRAGMA busy_timeout=0")
        links = v.trial.service()
        links.journal = other
        observer = ClinicalChanges(links, schema=linked.CLINICAL, now=lambda: v.now)

        def while_reading(*args, **kwargs):
            # The mock read already owns the journal's serialization point.
            with self.assertRaises(sqlite3.OperationalError) as busy:
                check_history(observer, v.key, self.legacy, self.candidate, ())
            self.assertEqual(busy.exception.sqlite_errorcode, sqlite3.SQLITE_BUSY)
            return response

        with patch.object(v.peer, "read_facts", side_effect=while_reading):
            v.stage()
        with self.assertRaises(EhrRefusal):
            check_history(observer, v.key, self.legacy, self.candidate, ())
        v.assert_clean()

    def test_missing_fact_with_saved_charge_provenance_cannot_pass(self):
        v = self.visit
        v.stage()
        self.assertEqual(len(self.inspect()), 3)
        v.db.db.execute("DELETE FROM facts WHERE kind='Procedure'")
        v.restart()
        with self.assertRaises(EhrRefusal):
            self.inspect()
        v.assert_clean()

    def test_queued_content_is_checked_again_under_the_original_identity(self):
        original = deepcopy(self.visit.notice)
        self.assertEqual(len(self.inspect(original)), 1)
        candidate = deepcopy(original)
        candidate["payload"]["resource_refs"][0]["version"] = MAX_VERSION + 1
        with self.assertRaises(EhrRefusal):
            self.inspect(original, candidate)
        self.assertEqual(len(self.inspect(original)), 1)
        invalid = deepcopy(original)
        invalid["payload"]["resource_refs"][0]["version"] = 1.0
        self.assertTrue(self.legacy.is_valid(invalid))
        with self.assertRaises(EhrRefusal):
            self.inspect(invalid)
        other = deepcopy(original)
        other["payload"]["resource_refs"][0]["version"] = 2
        with self.assertRaises(EhrRefusal):
            self.inspect(original, other)
        self.visit.assert_clean()

    def test_coded_extra_targets_need_reconciliation(self):
        notice = deepcopy(self.visit.notice)
        notice["payload"].update(retraction_reason="entered_in_error", supersedes=[linked.pointer(suffix="-OTHER")])
        self.assertTrue(self.legacy.is_valid(notice))
        with self.assertRaises(EhrRefusal):
            self.inspect(notice)
        self.visit.assert_clean()


    def test_blank_identifier_under_either_validator_blocks_without_rewriting(self):
        notice = deepcopy(self.visit.notice)
        pointer = notice["payload"]["resource_refs"][0]
        for blank in ("\ufeff", " \ufeff\t", "\x85", "\x1e"):
            pointer["id"] = blank
            self.assertTrue(self.legacy.is_valid(notice))
            with self.assertRaises(EhrRefusal):
                self.inspect(notice)
        pointer["id"] = "\ufeffSYNTHETIC "
        self.assertEqual(self.inspect(notice), {("Procedure", pointer["id"], 1)})

    def test_ambiguous_or_malformed_queued_bytes_cannot_hide_prior_values(self):
        wire = json.dumps(self.visit.notice).encode()
        field = b'"version": 1'
        self.assertIn(field, wire)
        duplicate = wire.replace(field, b'"version": 9007199254740992, "version": 1')
        for malformed in (duplicate, wire[:-1], b"\xff", wire.replace(field, b'"version": NaN'),
                          wire.replace(field, b'"version": 1e9999999999999999999')):
            with self.assertRaises(EhrRefusal):
                check_history(self.visit.changes, self.visit.key, self.legacy, self.candidate, (malformed,))
        self.visit.assert_clean()

    def test_repeated_provenance_cannot_mask_a_float_as_an_integer(self):
        v = self.visit
        v.stage(linked.case(linked.DRAFT))
        v.stage(linked.case(linked.SENT))
        self.assertEqual(len(self.inspect()), 3)
        for charge in (linked.SENT, linked.DRAFT):
            v.db.db.execute("UPDATE provenance SET version=1 WHERE kind='Procedure'")
            v.db.db.execute("UPDATE provenance SET version=1.0 WHERE kind='Procedure' AND id=?", (charge,))
            with self.assertRaises(EhrRefusal):
                self.inspect()
        v.assert_clean()

    def test_identifier_must_round_trip_in_utf8(self):
        original = deepcopy(self.visit.notice)
        target = original["payload"]["resource_refs"][0]
        target["id"] = "\ud800"
        with self.assertRaises(EhrRefusal):
            self.inspect(original)
        target["id"] = "\U0001f600"
        self.assertEqual(self.inspect(original), {("Procedure", target["id"], 1)})

    def test_queued_retractions_compare_sanitized_content_against_retries_and_receipts(self):
        v = self.visit
        v.stage()
        absent = deepcopy(v.notice)
        del absent["payload"]["retraction_reason"]
        unknown = deepcopy(v.notice)
        unknown["payload"]["retraction_reason"] = "unmapped"
        originals = tuple(json.dumps(item).encode() for item in (absent, unknown, v.notice))
        self.assertEqual(len(check_history(v.changes, v.key, self.legacy, self.candidate, originals)), 3)
        v.assert_clean()
        event = v.receive(unknown)
        v.restart()
        self.assertEqual(len(self.inspect(absent, v.notice)), 3)
        self.assertEqual(v.receive(absent), event)
        self.assertEqual(originals, tuple(json.dumps(item).encode() for item in (absent, unknown, v.notice)))
        for field in ({"resource_refs": [linked.pointer(version=2)]}, {"retraction_reason": "entered_in_error"}):
            changed = deepcopy(v.notice)
            changed["payload"].update(field)
            with self.assertRaises(EhrRefusal):
                self.inspect(changed)
        self.assertEqual(len(v.work()), 1)

    def test_fractional_procedure_quantity_is_valid_and_compared_exactly(self):
        response = self.facts()
        response["payload"]["procedures"][0]["quantity"] = 1.5
        self.assertTrue(self.legacy.is_valid(response))
        self.assertEqual(self.inspect(response, response), self.inspect(self.facts()))
        wire = json.dumps(response).encode()
        different = wire.replace(b'"quantity": 1.5', b'"quantity": 1.50000000000000001')
        self.assertNotEqual(wire, different)
        with self.assertRaises(EhrRefusal):
            check_history(self.visit.changes, self.visit.key, self.legacy, self.candidate, (wire, different))
        self.visit.assert_clean()
