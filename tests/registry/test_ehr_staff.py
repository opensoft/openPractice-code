"""Portable tests for initial link versions. Native authorization runs in site_ehr_link."""

from contextlib import closing
from secrets import token_bytes
from types import SimpleNamespace
from unittest import TestCase

from open_practice.ehr_contract import EhrRefusal
from open_practice.ehr_store import _EXTRA
from open_practice.registry.ehr_staff import _clean, _version
from open_practice.registry.tokens import RegistryTokens
from open_practice.registry.transport import ApiFault
from ehr_journal_fixture import Database


class ProjectionTests(TestCase):
    def setUp(self):
        self.db = self.enterContext(closing(Database(":memory:")))
        self.db.sql = lambda statement, args: self.db.cursor().execute(statement, args).fetchall()
        self.db.execute("CREATE TABLE ehr_patient_projection (" + _EXTRA["patient_projection"] + ")")
        self.tokens = RegistryTokens(token_bytes(32))
        self.person = dict(practice_id="practice-a", patient_id="patient-a", revision="opaque-A")
        self.snapshot = dict(preferred_name="Synthetic", confidential_communication={"restrictions": []})

    def version(self, **kwargs):
        return _version(self.db, self.tokens, self.person, self.snapshot, **kwargs)

    def test_unchanged_snapshot_survives_an_unrelated_role_edit_and_key_order_change(self):
        self.assertEqual(self.version(), 1)
        self.person["revision"] = "opaque-B"
        self.snapshot = dict(reversed(list(self.snapshot.items())))
        self.assertEqual(self.version(), 1)
        self.assertEqual(self.version(read_only=True), 1)

    def test_privacy_change_and_reversion_are_two_observed_versions(self):
        self.assertEqual(self.version(), 1)
        self.snapshot["confidential_communication"]["restrictions"].append("no_phone")
        self.assertEqual(self.version(), 2)
        self.snapshot["confidential_communication"]["restrictions"].clear()
        self.assertEqual(self.version(), 3)

    def test_final_recheck_never_creates_or_replaces_a_version(self):
        with self.assertRaisesRegex(ApiFault, "refresh_search"):
            self.version(read_only=True)
        self.assertIsNone(self.db.execute("SELECT 1 FROM ehr_patient_projection").fetchone())
        self.assertEqual(self.version(), 1)
        self.snapshot["preferred_name"] = "Synthetic-Changed"
        with self.assertRaisesRegex(ApiFault, "refresh_search"):
            self.version(read_only=True)
        self.assertEqual(self.version(), 2)

    def test_counters_are_scoped_by_practice_and_patient(self):
        self.assertEqual(self.version(), 1)
        self.snapshot["preferred_name"] = "Synthetic-Changed"
        self.assertEqual(self.version(), 2)
        for changes in (dict(patient_id="patient-b"), dict(practice_id="practice-b")):
            self.assertEqual(_version(self.db, self.tokens, dict(self.person, **changes), self.snapshot), 1)
        self.assertEqual(self.version(), 2)
        rows = self.db.execute("SELECT * FROM ehr_patient_projection").fetchall()
        self.assertEqual(len(rows), 3)
        for value in ("practice-", "patient-", "Synthetic", "opaque-"):
            self.assertNotIn(value, str(rows))

    def test_counter_and_fingerprint_roll_back_together(self):
        self.assertEqual(self.version(), 1)
        self.db.commit()
        self.snapshot["preferred_name"] = "Synthetic-Changed"
        self.assertEqual(self.version(), 2)
        self.db.rollback()
        self.snapshot["preferred_name"] = "Synthetic"
        self.assertEqual(self.version(read_only=True), 1)

    def test_invalid_stored_ordinal_never_restarts_a_version_sequence(self):
        self.assertEqual(self.version(), 1)
        for ordinal in (0, -1):
            self.db.execute("UPDATE ehr_patient_projection SET ordinal=?", (ordinal,))
            for name in ("Synthetic", "Synthetic-Changed"):
                self.snapshot["preferred_name"] = name
                for read_only in (True, False):
                    with self.assertRaises(EhrRefusal):
                        self.version(read_only=read_only)
            self.assertEqual(self.db.execute("SELECT ordinal FROM ehr_patient_projection").fetchone(), (ordinal,))

    def test_preexisting_writes_are_refused(self):
        with self.assertRaises(EhrRefusal):
            _clean(SimpleNamespace(transaction_writes=1))
