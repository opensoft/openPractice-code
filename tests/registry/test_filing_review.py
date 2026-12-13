"""EB-17/18. No transport or portal. The Thread 1.0 schema is a pinned draft."""

from base64 import urlsafe_b64decode, urlsafe_b64encode
from concurrent.futures import ThreadPoolExecutor
from copy import copy
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier
from unittest import TestCase, skipUnless
from unittest.mock import patch

from open_practice import billing, manual_charge
from open_practice.ehr_contract import EhrRefusal
from open_practice.novitas_ack import correlate_acknowledgment
from open_practice.registry.context import RegistryAccessDenied
from open_practice.registry.ehr_review import LinkReviews, REVIEW_CAPABILITY
from open_practice.registry.filing_review import ATTEST, CANCEL, ENTER, EVIDENCE, FilingReview, FilingVisit
from open_practice.registry.transport import ApiFault
from open_practice.tests.test_billing import FLU_SETTINGS
from open_practice.tests.test_novitas_ack import response_999, response_277
from ehr_link_fixture import LinkTrial
from ehr_review_fixture import ReviewChart
from filing_fixture import FilingJournal


LINK = os.getenv("RATIFIED_PATIENT_LINK_SCHEMA")
THREAD = os.getenv("OPENPRACTICE_TEST_THREAD_SCHEMA")
KEY = "thr_SYN_1"
START = datetime(2026, 11, 27, 6, 59, 59, tzinfo=timezone.utc)
CHARGE = {
    "diagnoses": "Z23", "place_of_service": "60", "coverage_verified": True,
    "lines": [{"procedure_code": "G0008", "units": "1", "charge": "25.00", "diagnosis_pointers": "1"}],
}


@skipUnless(LINK and THREAD, "requires the patient-link and draft Thread schemas")
class FilingTests(TestCase):
    def setUp(self):
        folder = Path(self.enterContext(TemporaryDirectory()))
        self.trial = LinkTrial(folder, LINK)
        self.addCleanup(self.trial.close)
        self.trial.grant = replace(self.trial.grant, capabilities=self.trial.grant.capabilities | {
            REVIEW_CAPABILITY, ATTEST, CANCEL, ENTER, EVIDENCE,
        })
        self.chart = self.trial.chart = ReviewChart("chart-test", LINK)
        self.trial.patients["patient-1"].update(
            legal_name={"given": ["EXAMPLE"], "family": "DEMO-PATIENT1"}, birth_date="1950-01-01",
        )
        self.chart.patients["OC-1"]["name"] = "Other Synthetic"
        self.settings = dict(FLU_SETTINGS)
        self.now = START
        self.restart()
        service = self.trial.service()
        preview = service.preview({"mode": "link_existing", "patient_id": "patient-1", "ehr_patient_id": "OC-1"})
        result = service.confirm({"comparison": preview["comparison"], "confirmed": True})
        row = self.original = self.db.entry(result["link_id"])
        self.assertEqual(row["state"], "identity_review")
        self.visit = FilingVisit(
            KEY, "practice", "office", row["patient"], row["link_id"], row["review_id"], "SB-0001",
            "BILLING-TEST-000001", "2026-11-20", "OPC-000000001", "hld_SYN_1",
            self.trial.grant.roster_id, "cover-1", "manager-1", "2026-12-10T23:59:59-07:00", 30,
        )
        self.db.seed(self.visit)
        self.decision = {
            "visit_ref": self.visit.visit, "review_id": self.visit.review,
            "identity_verified": True, "final_signed": True, "basis": "two_identifiers",
        }

    def restart(self):
        self.trial.close()
        self.db = self.trial.links = FilingJournal(self.trial.path)
        self.gate = self.service(self.trial)

    def service(self, trial):
        return FilingReview(trial.service(), thread_schema=THREAD, now=lambda: self.now, settings=self.settings)

    def rows(self, query):
        return [tuple(r) for r in self.db.db.execute(query)]

    def unchanged(self):
        self.assertEqual(self.db.entry(self.visit.link), self.original)
        self.assertEqual(self.chart.status(self.visit.link), "identity_review")
        self.assertFalse(self.db.events())

    def empty(self):
        for table in ("releases", "restricted", "transitions", "allocation"):
            self.assertFalse(self.rows("SELECT * FROM " + table))

    def sign(self):
        self.gate.advance(KEY)
        return self.gate.attest(KEY, self.decision)["attestation_id"]

    def stage(self):
        return self.gate.queue(KEY, self.sign(), CHARGE)

    def expire_window(self):
        self.now += timedelta(minutes=30)

    def test_exact_threshold_and_notification_replay(self):
        self.now -= timedelta(microseconds=1)
        self.assertEqual(self.gate.advance(KEY)["state"], "waiting")
        with self.assertRaises(ApiFault):
            self.gate.attest(KEY, self.decision)
        self.assertFalse(self.rows("SELECT * FROM alerts"))
        self.now = START
        result = self.gate.advance(KEY)
        self.assertEqual(result["state"], "needs_attestation")
        self.assertEqual(result["threshold"], START.isoformat())
        self.restart()
        self.assertEqual(self.gate.advance(KEY), result)
        self.assertEqual(self.rows("SELECT recipient,kind FROM alerts"), [(self.visit.owner, "threshold_reached")])
        self.unchanged()
        self.empty()

    def test_missing_either_fact_or_basis_keeps_hold_and_raises_owned_work(self):
        self.gate.advance(KEY)
        for delta in ({"identity_verified": False}, {"final_signed": False}, {"basis": None}):
            result = self.gate.attest(KEY, {**self.decision, **delta})
            self.assertEqual((result["owner"], result["state"]), (self.visit.owner, "refused"))
            self.assertNotIn("attestation_id", result)
            self.restart()
            with self.assertRaises(ApiFault):
                self.gate.queue(KEY, "fake", CHARGE)
            self.assertEqual(self.gate.advance(KEY)["state"], "refused")
        self.assertEqual(self.rows("SELECT DISTINCT recipient FROM alerts WHERE kind='refused' ORDER BY 1"),
                         [("cover-1",), ("manager-1",), ("registrar-1",)])
        self.assertEqual(len(self.rows("SELECT * FROM attestations")), 3)
        self.assertEqual(self.db.filing_thread(KEY)["condition"], "held")
        self.unchanged()
        self.empty()

    def test_staff_entry_to_frozen_pair_and_simulated_acknowledgments_after_restart(self):
        with patch.object(billing, "read_mock_billing_facts", side_effect=AssertionError("clinical read")):
            proof = self.sign()
            self.trial.grant = replace(self.trial.grant, roster_id="cover-1", party_id="cover-party-1")
            queued = self.gate.queue(KEY, proof, CHARGE)
            self.assertEqual((queued["tier"], queued["can_cancel"], queued["state"]), (3, True, "queued"))
            self.assertEqual(self.rows("SELECT until FROM alerts WHERE kind='cancel_window'"), [(queued["cancel_until"],)])
            self.empty()
            with self.assertRaises(ApiFault):
                self.gate.reconstruct(KEY)
            self.restart()
            self.expire_window()
            self.now -= timedelta(microseconds=1)
            self.assertTrue(self.gate.advance(KEY)["can_cancel"])
            self.empty()
            self.now += timedelta(microseconds=1)
            self.assertFalse(self.gate.status(KEY)["can_cancel"])
            self.assertEqual(self.gate.advance(KEY)["state"], "released")
            self.restart()
            self.assertEqual(self.gate.advance(KEY)["state"], "released")
            payload, digest, frozen = self.gate.reconstruct(KEY)
        self.assertEqual(sha256(payload).hexdigest(), digest)
        self.assertIn(b"HI*ABK:Z23", payload)
        self.assertIn(b"SV1*HC:G0008*25*UN*1***1", payload)
        self.assertEqual(payload.split(b"*")[15], b"T")
        self.assertEqual(frozen["attestation"], {
            **self.decision, "id": proof, "at": START.isoformat(), "actor": self.visit.owner,
            "thread_id": KEY, "role": "registrar", "link_id": self.visit.link,
        })
        self.assertEqual(frozen["charge"]["actor"], "cover-1")
        self.assertEqual(frozen["charge"]["reason"], "identity_review")
        self.assertEqual(frozen["charge"]["source"], "manual")
        self.assertEqual(frozen["released_at"], queued["cancel_until"])
        self.assertEqual(frozen["tier"], 3)
        transition = json.loads(self.rows("SELECT body FROM transitions")[0][0])
        self.assertEqual(transition["release_hold_id"], self.visit.hold)
        self.assertNotEqual(transition["justifying_fact"]["ref"], proof)
        self.assertEqual(transition["justifying_fact"]["ref"], frozen["charge"]["id"])
        self.assertEqual(transition["fd5_tier"], "tier_3")
        self.assertFalse(transition["left_building"])
        self.assertEqual(self.db.filing_thread(KEY)["station"], "charged")
        self.unchanged()
        for reply in (response_999(payload, transaction=True), response_277(payload, summary_counts=True)):
            self.assertEqual(correlate_acknowledgment(payload, reply).status, "Accepted")
        self.trial.patients["patient-1"]["legal_name"] = {"family": "Synthetic Changed"}
        self.settings.clear()
        with patch("claimlab.x837p.build_segments", side_effect=AssertionError("new exporter")):
            self.assertEqual(self.gate.reconstruct(KEY), (payload, digest, frozen))
        self.assertEqual(self.rows("SELECT actor FROM history WHERE kind='reconstructed'"), [("cover-1",)] * 2)

    def test_cancel_one_microsecond_before_end_survives_restart_and_scheduler_retry(self):
        self.stage()
        self.expire_window()
        self.now -= timedelta(microseconds=1)
        self.assertEqual(self.gate.cancel(KEY)["state"], "cancelled")
        self.restart()
        self.now += timedelta(hours=1)
        self.assertEqual(self.gate.cancel(KEY)["state"], "cancelled")
        self.assertEqual(self.gate.advance(KEY)["state"], "cancelled")
        self.assertEqual(self.rows("SELECT actor FROM history WHERE kind='cancelled'"), [(self.visit.owner,)])
        self.unchanged()
        self.empty()

    def test_replay_of_approved_case_cannot_bypass_ordinary_billing_controls(self):
        self.stage()
        case = self.gate._work(self.visit)["case"]
        case.update(docstatus=1, manual_digest="a" * 64)
        for fn in (manual_charge.capture, manual_charge.approved):
            with self.assertRaises(ValueError):
                fn(case)
        with self.assertRaises(ValueError):
            billing.prepare_test_batch(self.settings, [case], control_number=6, now=self.now)
        self.empty()

    def test_wrong_review_visit_actor_timestamp_and_unsigned_variants_are_refused(self):
        self.gate.advance(KEY)
        for override in ({"actor": "impostor"}, {"at": START.isoformat()}, {"basis": "My note"},
                         {"basis": {}}, {"identity_verified": 1}, {"final_signed": "yes"},
                         {"review_id": "another"}, {"visit_ref": "another"}):
            with self.subTest(override=override), self.assertRaises(ApiFault):
                self.gate.attest(KEY, {**self.decision, **override})
        self.assertFalse(self.rows("SELECT * FROM attestations"))
        self.unchanged()
        self.empty()

    def test_authority_is_current_scoped_and_human(self):
        self.gate.advance(KEY)
        for override in ({"actor_kind": "agent"}, {"active": False}, {"office_ids": frozenset()},
                         {"practice_id": "other"}, {"roster_id": "someone-else"},
                         {"capabilities": frozenset({ATTEST})}, {"capabilities": frozenset({"patient.read"})}):
            with patch.object(self.trial, "grant", replace(self.trial.grant, **override)):
                with self.subTest(override=override), self.assertRaises(RegistryAccessDenied):
                    self.gate.attest(KEY, self.decision)
        self.assertFalse(self.rows("SELECT * FROM attestations"))
        self.empty()

    def test_valid_attestation_cannot_be_reused_for_another_visit_or_replaced_at_queue(self):
        other = replace(self.visit, thread="thr_SYN_2", visit="SB-0002", hold="hld_SYN_2", case="OPC-000000002")
        self.db.seed(other)
        first = self.sign()
        self.gate.advance(other.thread)
        second = self.gate.attest(other.thread, dict(self.decision, visit_ref=other.visit))["attestation_id"]
        with self.assertRaises(ApiFault):
            self.gate.queue(other.thread, first, CHARGE)
        self.db.db.execute("UPDATE attestations SET body=? WHERE id=?", (self.db.decision(first), second))
        with self.assertRaises(ApiFault):
            self.gate.queue(other.thread, second, CHARGE)
        self.empty()

    def test_closed_entry_and_existing_service_checks(self):
        proof = self.sign()
        for change in ({"subscriber_ref": "BILLING-TEST-000002"}, {"actor": "bypass"}, {"manual_final": True},
                       {"tier": 1}, {"cancel_until": START.isoformat()}, {"diagnoses": "Z23~SE*1"},
                       {"place_of_service": "11"}, {"place_of_service": None}, {"place_of_service": []},
                       {"lines": []}, {"coverage_verified": False},
                       {"lines": [dict(CHARGE["lines"][0], units="01")]}, {"lines": [{"notes": "free text"}]}):
            with self.subTest(change=change), self.assertRaises((ApiFault, ValueError)):
                self.gate.queue(KEY, proof, {**CHARGE, **change})
        self.assertEqual(self.gate.status(KEY)["state"], "attested")
        self.empty()

    def test_unsupported_thread_and_untrusted_release_parameters_fail_closed(self):
        original = self.db.filing_thread(KEY)
        hold = original["holds"][0]
        changes = [
            {"contract_version": "1.1"}, {"owner_ref": "unknown"}, {"station": "charged"},
            {"holds": [hold, dict(hold, reason="clinical_fact_retracted")]},
            {"holds": [dict(hold, hold_id="other")]},
            {"holds": [dict(hold, release={"irrelevant": "SYN"})]},
            {"holds": [dict(hold, release=dict(hold["release"], member_id="SYN001"))]},
            {"holds": [dict(hold, clock=dict(hold["clock"], due_at="2026-12-11T10:00:00Z"))]},
            {"holds": [dict(hold, release=dict(hold["release"], link_id="wrong"))]},
        ]
        for change in changes:
            self.db.update({**original, **change})
            with self.subTest(change=change), self.assertRaises(ApiFault):
                self.gate.advance(KEY)
        self.assertFalse(self.rows("SELECT * FROM work"))
        self.empty()

    def add_hold(self, reason):
        thread = self.db.filing_thread(KEY)
        thread["holds"].append({
            "hold_id": "hld_SYN_other", "reason": reason, "owner_ref": self.visit.owner,
            "release": {"work_ref": "work_SYN_1"},
        })
        self.db.update(thread)
        return thread

    def test_hold_after_queue_escalates_instead_of_escaping_or_reusing_an_old_window(self):
        self.stage()
        self.expire_window()
        before = self.db.filing_thread(KEY)
        expected = self.add_hold("clinical_fact_retracted")
        self.assertEqual(self.gate.advance(KEY)["state"], "held")
        self.assertEqual(self.db.filing_thread(KEY), expected)
        self.db.update(before)
        self.assertEqual(self.gate.advance(KEY)["state"], "needs_attestation")
        self.empty()
        self.unchanged()

    def test_independent_holds_still_block_billing(self):
        for reason in ("waiting_on_clinical_documentation", "same_person_reconciliation", "waiting_on_authorization"):
            before = self.db.filing_thread(KEY)
            expected = self.add_hold(reason)
            self.assertEqual(self.gate.advance(KEY)["state"], "held")
            with self.assertRaises(ApiFault):
                self.gate.attest(KEY, self.decision)
            self.assertEqual(self.db.filing_thread(KEY), expected)
            self.db.update(before)
            self.gate.advance(KEY)
        self.empty()
        self.unchanged()

    def test_revocation_while_queued_blocks_release(self):
        self.stage()
        LinkReviews(self.trial.service()).revoke({"link_id": self.visit.link, "reason": "wrong_patient"})
        self.expire_window()
        self.assertEqual(self.gate.advance(KEY)["state"], "stopped")
        self.assertEqual(self.db.entry(self.visit.link)["state"], "revoked")
        self.empty()

    def stage_original(self):
        from open_practice.tests.test_billing import LEGACY_DEMO_FAMILY
        from open_practice.test_subscriber_roster import RehearsalRoster

        self.trial.patients["patient-1"]["legal_name"]["family"] = LEGACY_DEMO_FAMILY
        with patch("open_practice.test_subscriber_roster.CURRENT", RehearsalRoster.ORIGINAL):
            self.assertEqual(self.stage()["state"], "queued")
            self.assertNotIn("rehearsal_roster", self.gate._work(self.visit))
        self.restart()

    def test_original_queue_keeps_cancel_window_and_exact_subscriber(self):
        self.stage_original()
        self.assertTrue(self.gate.advance(KEY)["can_cancel"])
        self.empty()
        self.expire_window()
        self.assertEqual(self.gate.advance(KEY)["state"], "released")
        self.restart()
        payload, digest, _ = self.gate.reconstruct(KEY)
        self.assertIn(b"NM1*IL*1*PATIENT1*EXAMPLE*", payload)
        self.assertEqual(sha256(payload).hexdigest(), digest)

    def test_original_queue_stops_if_subscriber_changes_to_marked_name(self):
        self.stage_original()
        self.trial.patients["patient-1"]["legal_name"]["family"] = "DEMO-PATIENT1"
        self.expire_window()
        self.assertEqual(self.gate.advance(KEY)["state"], "stopped")
        self.empty()

    def test_marked_queue_stops_if_subscriber_changes_to_original_name(self):
        from open_practice.tests.test_billing import LEGACY_DEMO_FAMILY

        self.stage()
        self.trial.patients["patient-1"]["legal_name"]["family"] = LEGACY_DEMO_FAMILY
        self.expire_window()
        self.assertEqual(self.gate.advance(KEY)["state"], "stopped")
        self.empty()

    def test_new_patient_identity_while_queued_stops_the_old_release(self):
        self.stage()
        self.trial.patients["patient-1"]["birth_date"] = "1950-02-02"
        self.expire_window()
        self.assertEqual(self.gate.advance(KEY)["state"], "stopped")
        self.empty()

    def test_no_release_if_patient_deactivated(self):
        self.stage()
        self.trial.patients["patient-1"]["active"] = False
        self.expire_window()
        self.assertEqual(self.gate.advance(KEY)["state"], "stopped")
        self.empty()

    def test_fail_closed_if_approval_or_notice_disappears_before_release(self):
        self.stage()
        self.expire_window()
        self.db.db.execute("DELETE FROM alerts WHERE kind='cancel_window'")
        with self.assertRaises(ApiFault):
            self.gate.advance(KEY)
        self.empty()

    def test_release_rechecks_approval_and_profile(self):
        self.stage()
        self.expire_window()
        with patch.dict(self.settings, submitter_name="OTHER"), self.assertRaises(ApiFault):
            self.gate.advance(KEY)
        self.db.db.execute("DELETE FROM attestations")
        with self.assertRaises(ApiFault):
            self.gate.advance(KEY)
        self.empty()

    def test_window_must_finish_before_filing_and_no_catchup_after_expiry(self):
        self.now = self.visit.clocks()[1] - timedelta(minutes=30)
        self.assertEqual(self.stage()["state"], "stopped")
        self.assertEqual(self.rows("SELECT COUNT(*) FROM alerts WHERE kind='no_cancel_window'"), [(3,)])
        self.empty()

    def test_expired_visit_is_escalated_without_releasing_or_restarting(self):
        self.stage()
        self.now = self.visit.clocks()[1]
        self.assertEqual(self.gate.advance(KEY)["state"], "expired")
        self.restart()
        self.assertEqual(self.gate.advance(KEY)["state"], "expired")
        self.assertEqual(self.rows("SELECT COUNT(*) FROM alerts WHERE kind='expired'"), [(3,)])
        self.empty()

    def test_policy_uses_denver_calendar_days_across_daylight_saving_time(self):
        visit = replace(self.visit, deadline="2026-11-05T23:59:59-07:00")
        threshold, deadline = visit.clocks()
        self.assertEqual(deadline - threshold, timedelta(days=14, hours=1))
        for option in ({"deadline": "2026-12-10T23:59:59-06:00"}, {"deadline": "2026-12-10T23:59:59"},
                       {"cancel_minutes": 0}, {"threshold_days": False}):
            with self.assertRaises(ValueError):
                replace(visit, **option).clocks()

    def test_cancellation_after_deadline_cannot_override_release(self):
        self.stage()
        self.expire_window()
        with self.assertRaises(ApiFault):
            self.gate.cancel(KEY)
        self.gate.advance(KEY)
        with self.assertRaises(ApiFault):
            self.gate.cancel(KEY)
        self.assertEqual(self.gate.status(KEY)["state"], "released")

    def test_notice_failure_rolls_back_charge_and_countdown(self):
        proof = self.sign()
        with patch.object(self.db, "alert", side_effect=RuntimeError), self.assertRaises(RuntimeError):
            self.gate.queue(KEY, proof, CHARGE)
        self.restart()
        self.assertEqual(self.gate.status(KEY)["state"], "attested")
        self.assertFalse(self.rows("SELECT kind FROM history WHERE kind='cancel_window'"))
        self.empty()

    def test_late_failure_rolls_back_both_records_and_transition_and_reuses_control(self):
        self.stage()
        self.expire_window()
        with patch.object(self.db, "event", side_effect=RuntimeError), self.assertRaises(RuntimeError):
            self.gate.advance(KEY)
        self.restart()
        self.empty()
        self.assertEqual(self.db.filing_thread(KEY)["condition"], "held")
        self.assertEqual(self.gate.status(KEY)["state"], "queued")
        self.assertEqual(self.gate.advance(KEY)["state"], "released")
        self.assertEqual(self.rows("SELECT control FROM allocation"), [(1,)])

    def test_two_due_workers_release_exactly_once(self):
        self.stage()
        self.expire_window()
        start = Barrier(2)

        def worker():
            trial = copy(self.trial)
            trial.links = FilingJournal(trial.path)
            try:
                start.wait(timeout=10)
                return self.service(trial).advance(KEY)["state"]
            finally:
                trial.close()

        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(worker) for _ in range(2)]
            self.assertEqual([future.result(timeout=15) for future in futures], ["released", "released"])
        for table in ("releases", "restricted", "transitions", "allocation"):
            self.assertEqual(len(self.rows("SELECT * FROM " + table)), 1)
        self.assertEqual(self.rows("SELECT COUNT(*) FROM alerts WHERE kind='released'"), [(1,)])
        self.unchanged()

    def test_sensitive_provenance_and_codes_stay_private_and_tampering_blocks_readback(self):
        self.stage()
        self.expire_window()
        self.gate.advance(KEY)
        redacted, = self.rows("SELECT body FROM releases")
        # A short code can occur by chance in base64. Authenticate each sealed
        # body and check its canonical encoding before scanning the clear fields.
        protected = {
            "work": ("work", self.gate._work_scope(self.visit)),
            "work_versions": ("work", self.gate._work_scope(self.visit)),
            "restricted": ("snapshot", json.loads(redacted[0])["snapshot"]),
            "attestations": ("decision", self.gate._binding(self.visit)),
        }
        for table in ("alerts", "history", "releases", "transitions", *protected):
            rows = self.rows("SELECT * FROM " + table)
            self.assertTrue(rows, table)
            for row in rows:
                if table in protected:
                    *row, body = row
                    self.assertIsInstance(body, bytes)
                    self.assertTrue(urlsafe_b64encode(urlsafe_b64decode(body)) == body, table)
                    self.assertTrue(self.gate._open(*protected[table], body), table)
                for marker in ("1950-01-01", "DEMO-PATIENT1", "G0008", "Z23", "BILLING-TEST-", "two_identifiers"):
                    self.assertFalse(marker in str(row), f"Unexpected private value in {table}")
        self.assertNotIn(self.visit.link, redacted[0])
        self.assertNotIn(self.visit.owner, redacted[0])
        with patch.object(self.trial, "grant", replace(self.trial.grant, capabilities=frozenset({"patient.read"}))):
            with self.assertRaises(RegistryAccessDenied):
                self.gate.reconstruct(KEY)
        self.db.db.execute("UPDATE restricted SET body=?", (b"changed",))
        with self.assertRaises(ApiFault):
            self.gate.reconstruct(KEY)
        self.assertFalse(self.rows("SELECT actor FROM history WHERE kind='reconstructed'"))

    def test_schema_substitution_refused_before_work_or_alert(self):
        with patch.object(self.gate, "schema", LINK), self.assertRaises(EhrRefusal):
            self.gate.advance(KEY)
        self.assertFalse(self.rows("SELECT * FROM alerts"))
        self.empty()

    def test_stale_saved_queue_cannot_undo_cancellation(self):
        self.stage()
        obsolete = self.db.work(KEY)
        self.gate.cancel(KEY)
        self.db.db.execute("UPDATE work SET body=? WHERE id=?", (obsolete, KEY))
        self.restart()
        self.expire_window()
        with self.assertRaises(ApiFault):
            self.gate.advance(KEY)
        self.empty()

    def test_departed_member_cannot_read_frozen_evidence_with_a_cached_grant(self):
        self.stage()
        self.expire_window()
        self.gate.advance(KEY)
        self.db.db.execute("DELETE FROM roster WHERE ref=?", (self.visit.owner,))
        with self.assertRaises(RegistryAccessDenied):
            self.gate.reconstruct(KEY)
        self.assertFalse(self.rows("SELECT kind FROM history WHERE kind='reconstructed'"))

    def test_scoped_inbox_shows_window_and_cancel_action_only_to_notified_staff(self):
        queued = self.stage()
        self.restart()
        messages = self.gate.inbox()
        self.assertEqual(len(messages), 1)
        message, = messages
        self.assertEqual(message, {
            "thread": KEY, "event": "cancel_window", "state": "queued", "tier": 3,
            "deadline": queued["deadline"], "cancel_until": queued["cancel_until"], "can_cancel": True,
        })
        with patch.object(self.trial, "grant", replace(self.trial.grant, roster_id="manager-1")):
            self.assertEqual(self.gate.inbox(), [])
        self.gate.cancel(KEY)
        self.assertFalse(self.gate.inbox())

    def test_reconstruction_holds_a_repartitioned_segment_without_recording_success(self):
        self.stage()
        self.expire_window()
        self.gate.advance(KEY)
        body, = self.rows("SELECT body FROM releases")[0]
        release = json.loads(body)
        control = next(row for row in release["segments"] if row[0] == "HL")
        control[-2:] = ["*".join(control[-2:])]
        self.db.db.execute("UPDATE releases SET body=?", (json.dumps(release),))
        self.assert_reconstruction_held()

    def test_unreadable_release_and_invalid_snapshot_reference_hold_reconstruction(self):
        self.stage()
        self.expire_window()
        self.gate.advance(KEY)
        body, = self.rows("SELECT body FROM releases")[0]
        release = json.loads(body)
        invalid = {
            "invalid JSON": "{",
            "duplicate field": '{"segments":["SYNTHETIC"],' + body[1:],
            "invalid pointer": json.dumps({**release, "snapshot": []}),
            "unexpected field": json.dumps({**release, "patient": "SYNTHETIC"}),
            "wrong metadata": json.dumps({**release, "registry_scope": []}),
        }
        for reason, damaged in invalid.items():
            with self.subTest(reason=reason):
                self.db.db.execute("UPDATE releases SET body=?", (damaged,))
                self.assert_reconstruction_held()
        self.db.db.execute("DELETE FROM releases")
        self.assert_reconstruction_held()

    def assert_reconstruction_held(self):
        with self.assertRaises(ApiFault) as refused:
            self.gate.reconstruct(KEY)
        self.assertEqual((refused.exception.status, refused.exception.code), (409, "action_held"))
        self.assertFalse(self.rows("SELECT kind FROM history WHERE kind='reconstructed'"))

    def test_historical_reconstruction_survives_new_policy_and_review(self):
        self.stage()
        self.expire_window()
        self.gate.advance(KEY)
        original = self.gate.reconstruct(KEY)
        binding = json.loads(self.rows("SELECT binding FROM visits")[0][0])
        binding.update(review="later", cancel_minutes=90, deadline="2027-02-01T23:59:59-07:00")
        self.db.db.execute("UPDATE visits SET binding=?", (json.dumps(binding),))
        self.restart()
        self.assertEqual(self.gate.reconstruct(KEY), original)

    def test_an_updated_review_cannot_consume_a_pending_queue(self):
        self.stage()
        binding = json.loads(self.rows("SELECT binding FROM visits")[0][0])
        binding.update(review="later")
        self.db.db.execute("UPDATE visits SET binding=?", (json.dumps(binding),))
        self.expire_window()
        with self.assertRaises(ApiFault):
            self.gate.advance(KEY)
        self.empty()
