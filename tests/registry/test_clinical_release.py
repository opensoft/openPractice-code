"""Signed mock visit to native Billing Case and Claim Batch with an isolated link journal."""

from base64 import b64encode
from dataclasses import replace
import json
from datetime import timezone
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase, skipUnless
from unittest.mock import patch
from uuid import uuid4

from open_practice import mock_openchart as chart
from open_practice.charting import CONTRACT
from open_practice.clinical_handoff import SCHEMA_SHA256
from open_practice.registry.clinical_changes import (
    CAPTURE, CORRECT, REVIEW, SUBMIT, WITHDRAW, ClinicalChanges, Delivery,
)
from open_practice.tests.test_novitas_ack import response_277, response_999
from clinical_changes_fixture import ClinicalJournal
from ehr_link_fixture import ChartDouble, LinkTrial
import test_manual_release as manual
from test_clinical_changes import CHANNEL, CLINICAL, DRAFT, PATIENT, REF, SUBSCRIBER, case, pointer


@skipUnless(PATIENT and CLINICAL, "requires pinned patient-link and clinical schemas")
class ClinicalReleaseTests(TestCase):
    def setUp(self):
        h = self.h = manual.ManualReleaseTests()
        h.setUp()
        self.addCleanup(h.doCleanups)
        h.site.conf = {
            "open_practice_novitas_test": 1, "open_practice_mock_clinical_review": 1,
            "open_practice_mock_clinical_facts": {"schema_path": CLINICAL, "billable_facts_supported": True},
        }
        h.case.clear()
        h.case.update(**case(), charge_source="Chart", flags={}, docstatus=0)
        h.case.charges[0].pop("procedure_ref")
        h.batch.billing_cases = [manual.Document(billing_case=DRAFT)]
        h.site.get_all = self.get_all
        trial = self.trial = LinkTrial(Path(self.enterContext(TemporaryDirectory())), PATIENT)
        self.addCleanup(trial.close)
        trial.grant = replace(trial.grant, capabilities=trial.grant.capabilities | {CAPTURE, SUBMIT, REVIEW})
        h.site.session.user = trial.user
        trial.patients[SUBSCRIBER] = dict(
            trial.patients.pop("patient-1"), patient_id=SUBSCRIBER, birth_date="1950-01-01",
            legal_name={"given": ["EXAMPLE"], "family": "DEMO-PATIENT1"},
        )
        trial.chart = ChartDouble(chart.ISSUER, PATIENT)
        trial.chart.route = replace(trial.chart.route, practice_issuer="openpractice-test")
        self.link = chart._linked_patient(REF)
        target = self.link.ehr_patient[2]
        trial.chart.patients[target] = dict(trial.chart.patients.pop("OC-1"), id=target,
                                            name="EXAMPLE DEMO-PATIENT1", birth_date="1950-01-01")
        self.channels = {}
        self.restart()
        self.db.db.execute("INSERT INTO staff VALUES ('practice','office','registrar-1',0)")
        links = self.changes.links
        with patch("open_practice.registry.ehr_link.uuid4", side_effect=[self.link.link_id, uuid4()]):
            view = links.preview({"mode": "link_existing", "patient_id": SUBSCRIBER, "ehr_patient_id": target})
        links.confirm({"comparison": view["comparison"], "confirmed": True})
        self.assertEqual(self.db.active(self.link.link_id), self.link)
        self.channels[CHANNEL] = Delivery(links.route, self.link, WITHDRAW, "billing", "publisher",
                                          CONTRACT, "1.0", SCHEMA_SHA256)
        self.notice = chart._envelope(REF, WITHDRAW)
        self.notice["payload"] = {"resource_refs": [pointer()], "retraction_reason": "withdrawn"}

    def get_all(self, kind, *, filters, fields):
        self.assertEqual(kind, "OpenPractice Billing Case")
        if filters.get("clinical_review_sha256"):
            self.assertEqual(filters["claim_batch"], self.h.batch.name)
            return [manual.Document({k: self.h.case.get(k) for k in fields})]
        return []

    def restart(self):
        t = self.trial
        t.close()
        self.db = t.links = ClinicalJournal(t.path, t.tokens, self.channels)
        self.changes = ClinicalChanges(t.service(), schema=CLINICAL, now=lambda: manual.NOW.replace(tzinfo=timezone.utc))
        self.h.site.local.clinical_changes = self.changes

    def approve(self):
        self.h.draft()
        self.h.submit()

    def withdraw(self):
        return self.changes.receive(CHANNEL, self.notice)

    def test_stale_signed_read_after_withdrawal_cannot_freeze_a_file(self):
        self.approve()
        self.withdraw()
        self.restart()
        with self.assertRaisesRegex(ValueError, "clinical"):
            self.h.release()
        self.assertIsNone(self.h.snapshot)
        self.assertIsNone(self.h.batch.frozen_billing)
        self.assertIsNone(self.h.case.claim_batch)
        work, = self.changes.work(self.link.link_id)
        self.assertEqual((work["charge"], work["kind"], work["owner"]), (DRAFT, "hold", "registrar-1"))

    def record(self):
        batch = self.h.batch
        batch.previous = manual.Document(batch)
        batch.portal_reference = "SYNTHETIC-TEST-17"
        batch.before_update_after_submit()

    def review(self, *args):
        return self.h.cases.review_clinical_change(DRAFT, *args)

    def frozen(self):
        h = self.h
        return (h.batch.frozen_billing, h.batch.phi_snapshot_ref, h.snapshot.frozen_phi,
                h.batch.file_sha256, h.batch.portal_reference, h.batch.upload_file_sha256)

    def test_withdrawal_after_freeze_holds_download_and_new_upload(self):
        self.approve()
        self.h.release()
        before = self.frozen()
        self.withdraw()
        with self.assertRaisesRegex(ValueError, "clinical"):
            self.h.download()
        self.assertNotIn("filecontent", self.h.site.local.response)
        self.assertEqual(self.h.events, [])
        self.assertEqual(self.frozen(), before)
        with self.assertRaisesRegex(ValueError, "clinical"):
            self.record()
        self.assertIsNone(self.h.batch.upload_file_sha256)
        self.assertEqual(self.review()["actions"], ())
        self.assertEqual(self.review()["kind"], "hold")
        with self.assertRaises(PermissionError):
            self.review(self.review()["id"], "void")

    def acknowledge(self, payload, *, report=None):
        h = self.h
        get_doc = h.site.get_doc
        saved = []
        def create(kind=None, name=None, **values):
            if values.get("doctype") == "OpenPractice Claim Acknowledgment":
                return manual.Document(insert=lambda **_: saved.append(manual.Document(values)))
            return get_doc(kind, name, **values)

        def save():
            h.batch.previous = manual.Document(h.batch)
            h.batch.before_update_after_submit()

        h.batch.save = save
        self.enterContext(patch.object(type(h.batch), "check_permission",
                                       lambda _, p: self.assertIn(p, ("read", "write"))))
        h.site.get_doc = create
        h.site.db.get_values.return_value = saved
        for raw in [response_999(payload, transaction=True), report or response_277(payload, summary_counts=True)]:
            h.batches.record_novitas_acknowledgment(h.batch.name, b64encode(raw).decode())
        self.assertEqual([r.report_type for r in saved], ["999", "277CA"])
        self.assertTrue(all(r.outbound_sha256 == h.batch.file_sha256 for r in saved))
        if report is None:
            self.assertEqual(h.batch.portal_result, "Accepted")
        return saved

    def test_submitted_withdrawal_preserves_pair_and_both_reports_through_a_staff_choice(self):
        self.approve()
        h = self.h
        h.release()
        original = h.download()
        self.assertIn(b"NM1*IL*1*DEMO-PATIENT1*EXAMPLE*", original)
        self.assertIn(b"SV1*HC:G0008", original)
        self.assertIn(b"HI*ABK:Z23", original)
        self.assertEqual(sha256(original).hexdigest(), h.batch.file_sha256)
        self.record()
        self.assertEqual(h.batch.upload_file_sha256, h.batch.file_sha256)
        before = self.frozen()
        reports = self.acknowledge(original)
        copies = [dict(r) for r in reports]
        self.restart()
        self.db.db.execute("UPDATE links SET state='revoked' WHERE link_id=?", (self.link.link_id,))
        with patch.object(chart, "read_mock_response", side_effect=AssertionError("chart read")):
            event = self.withdraw()
            self.assertEqual(event, self.withdraw())
            item = self.review()
            self.assertEqual(item["reason"], "withdrawn by the EHR")
            self.assertEqual(item["actions"], ("correct", "void"))
            self.assertEqual(self.review(item["id"], "void"), {"status": "recorded"})
            with self.assertRaises(PermissionError):
                self.review(item["id"], "correct")
            self.restart()
            self.assertEqual(self.review()["decision"], "void")
            self.assertEqual(self.review()["actions"], ())
            self.assertEqual(original, h.download())
            self.assertEqual(h.batches.compare_submitted_diagnoses(DRAFT)["status"], "unavailable")
        self.assertEqual(self.frozen(), before)
        self.assertEqual(reports, copies)
        self.assertEqual(h.batch.portal_result, "Accepted")
        self.assertEqual(self.db.db.execute("SELECT submission FROM charges").fetchone()[0], h.batch.name)
        self.assertEqual(self.db.db.execute("SELECT count(*) FROM frozen").fetchone()[0], 0)

    def test_correction_allows_only_a_correction_and_superseded_action_is_refused(self):
        self.approve()
        self.h.release()
        self.record()
        with patch.dict(self.channels, {CHANNEL: replace(self.channels[CHANNEL], operation=CORRECT)}):
            self.changes.receive(CHANNEL, dict(self.notice, message_type=CORRECT, message_id=str(uuid4()), payload={
                "resource_refs": [pointer("Condition", "-DX-1", 2)], "supersedes": [pointer("Condition", "-DX-1")],
            }))
        task = self.review()
        self.assertEqual(task["actions"], ("correct",))
        with self.assertRaises(PermissionError):
            self.review(task["id"], "void")
        self.withdraw()
        with self.assertRaises(PermissionError):
            self.review(task["id"], "correct")
        self.review(self.review()["id"], "correct")
        self.assertEqual(self.review()["decision"], "correct")

    def test_case_approval_restores_server_stamp_and_cannot_approve_a_held_draft(self):
        self.h.case.clinical_review_sha256 = "untrusted"
        self.h.draft()
        stamp = self.h.case.clinical_review_sha256
        self.assertRegex(stamp, "^[a-f0-9]{64}$")
        self.withdraw()
        self.h.case.clinical_review_sha256 = None
        with self.assertRaisesRegex(ValueError, "clinical"):
            self.h.submit()
        self.assertEqual(self.h.case.clinical_review_sha256, stamp)

    def test_missing_port_or_switch_cannot_downgrade_an_approved_case(self):
        self.approve()
        with patch.object(self.h.site.local, "clinical_changes", None):
            with self.assertRaisesRegex(ValueError, "clinical"):
                self.h.release()
        self.h.site.conf.pop("open_practice_mock_clinical_review")
        with self.assertRaisesRegex(ValueError, "clinical"):
            self.h.release()
        self.assertIsNone(self.h.snapshot)

    def test_changed_charge_or_unbound_case_cannot_release(self):
        self.approve()
        self.h.case.charges[0]["charge"] = "25.01"
        with self.assertRaisesRegex(ValueError, "clinical"):
            self.h.release()
        self.h.case.charges[0]["charge"] = "25.00"
        self.h.case.clinical_review_sha256 = None
        with self.assertRaisesRegex(ValueError, "clinical"):
            self.h.release()
        self.assertIsNone(self.h.snapshot)

    def test_frozen_batch_requires_the_exact_case_set_before_upload(self):
        self.approve()
        self.h.release()
        self.h.site.get_all = lambda *_, **kwargs: []
        with self.assertRaisesRegex(ValueError, "clinical"):
            self.h.download()
        self.assertEqual(self.h.events, [])

    def test_reviewer_must_have_both_roles_current_session_and_registry_authority(self):
        self.approve()
        self.h.release()
        self.record()
        self.assertEqual(self.review(), {"status": "none"})
        self.withdraw()
        item = self.review()
        for role in list(self.h.roles):
            self.h.roles.remove(role)
            with self.assertRaises(PermissionError):
                self.review()
            self.h.roles.add(role)
        with patch.object(self.h.site.session, "user", "other@example.invalid"):
            with self.assertRaises(PermissionError):
                self.review()
        self.trial.grant = replace(self.trial.grant, capabilities=self.trial.grant.capabilities - {REVIEW})
        with self.assertRaises(PermissionError):
            self.review(item["id"], "correct")
        self.assertIsNone(self.db.db.execute("SELECT decision FROM work").fetchone()[0])
        self.assertTrue(self.h.site.flags.clinical_change_read)

    def test_inactive_grant_and_lost_binding_refuse_release(self):
        self.approve()
        with patch.object(self.trial, "grant", replace(self.trial.grant, active=False)):
            with self.assertRaisesRegex(ValueError, "clinical"):
                self.h.release()
        self.db.db.execute("DELETE FROM charges")
        with self.assertRaisesRegex(ValueError, "clinical"):
            self.h.release()
        self.assertIsNone(self.h.snapshot)

    def freeze_original(self):
        from open_practice.tests.test_billing import LEGACY_DEMO_FAMILY
        from open_practice.test_subscriber_roster import RehearsalRoster

        self.trial.patients[SUBSCRIBER]["legal_name"]["family"] = LEGACY_DEMO_FAMILY
        with patch("open_practice.test_subscriber_roster.CURRENT", RehearsalRoster.ORIGINAL):
            self.approve()
            self.h.release()
            original = self.h.download()
            self.assertIn(b"NM1*IL*1*PATIENT1*EXAMPLE*", original)
        self.restart()
        return original

    def test_original_frozen_rehearsal_keeps_its_first_upload_and_both_reports(self):
        original = self.freeze_original()
        pair = self.frozen()[:4]
        self.assertEqual(self.h.download(), original)
        self.record()
        self.assertEqual(self.h.batch.upload_file_sha256, sha256(original).hexdigest())
        self.acknowledge(original)
        self.restart()
        self.assertEqual(self.frozen()[:4], pair)
        self.assertEqual(self.h.download(), original)

    def test_prior_approval_cannot_release_after_roster_and_patient_both_change(self):
        from open_practice.tests.test_billing import LEGACY_DEMO_FAMILY
        from open_practice.test_subscriber_roster import RehearsalRoster

        name = self.trial.patients[SUBSCRIBER]["legal_name"]
        name["family"] = LEGACY_DEMO_FAMILY
        with patch("open_practice.test_subscriber_roster.CURRENT", RehearsalRoster.ORIGINAL):
            self.approve()
        name["family"] = "DEMO-PATIENT1"
        with self.assertRaisesRegex(ValueError, "clinical"):
            self.h.release()
        self.assertIsNone(self.h.snapshot)
        self.assertIsNone(self.h.batch.frozen_billing)

    def test_original_submitted_rehearsal_compare_needs_matching_identity_and_live_link(self):
        from open_practice.tests.test_billing import LEGACY_DEMO_FAMILY

        self.freeze_original()
        self.record()
        self.restart()
        compare = self.h.batches.compare_submitted_diagnoses
        self.assertEqual(compare(DRAFT)["status"], "unchanged")
        with patch.object(self.h.site, "get_all", return_value=[]):
            self.assertEqual(compare(DRAFT)["status"], "unavailable")
        name = self.trial.patients[SUBSCRIBER]["legal_name"]
        name["family"] = "DEMO-PATIENT1"
        with patch.object(chart, "read_mock_response", side_effect=AssertionError("chart read")):
            self.assertEqual(compare(DRAFT)["status"], "unavailable")
            name["family"] = LEGACY_DEMO_FAMILY
            self.db.db.execute("UPDATE links SET state='revoked' WHERE link_id=?", (self.link.link_id,))
            self.assertEqual(compare(DRAFT)["status"], "unavailable")

    def test_original_frozen_rehearsal_still_checks_identity_and_withdrawal(self):
        from open_practice.tests.test_billing import LEGACY_DEMO_FAMILY

        self.freeze_original()
        name = self.trial.patients[SUBSCRIBER]["legal_name"]
        name["family"] = "DEMO-PATIENT1"
        with self.assertRaisesRegex(ValueError, "clinical"):
            self.h.download()
        name["family"] = LEGACY_DEMO_FAMILY
        self.withdraw()
        with self.assertRaisesRegex(ValueError, "clinical"):
            self.h.download()
        with self.assertRaisesRegex(ValueError, "clinical"):
            self.record()
        self.assertIsNone(self.h.batch.upload_file_sha256)

    def test_marked_frozen_rehearsal_cannot_fall_back_to_the_old_name(self):
        from open_practice.tests.test_billing import LEGACY_DEMO_FAMILY

        self.approve()
        self.h.release()
        self.trial.patients[SUBSCRIBER]["legal_name"]["family"] = LEGACY_DEMO_FAMILY
        with self.assertRaisesRegex(ValueError, "clinical"):
            self.h.download()
        with self.assertRaisesRegex(ValueError, "clinical"):
            self.record()
        self.assertIsNone(self.h.batch.upload_file_sha256)

    def test_legacy_rehearsal_name_is_not_an_alias_at_release(self):
        from open_practice.tests.test_billing import LEGACY_DEMO_FAMILY

        self.approve()
        self.trial.patients[SUBSCRIBER]["legal_name"]["family"] = LEGACY_DEMO_FAMILY
        with self.assertRaisesRegex(ValueError, "clinical"):
            self.h.release()
        self.assertIsNone(self.h.snapshot)
        self.assertIsNone(self.h.batch.frozen_billing)

    def test_clinical_patient_must_still_match_the_synthetic_subscriber(self):
        self.approve()
        self.trial.patients[SUBSCRIBER]["birth_date"] = "1960-01-01"
        with self.assertRaisesRegex(ValueError, "clinical"):
            self.h.release()
        self.assertIsNone(self.h.snapshot)

    def test_removing_the_frozen_binding_cannot_turn_a_hold_into_a_legacy_download(self):
        self.approve()
        self.h.release()
        self.withdraw()
        billing = json.loads(self.h.batch.frozen_billing)
        del billing["clinical_review_sha256"]
        self.h.batch.frozen_billing = json.dumps(billing)
        self.h.site.db.exists.side_effect = lambda kind, filters: "clinical_review_sha256" in filters
        with self.assertRaisesRegex(ValueError, "clinical"):
            self.h.download()

    def test_changed_batch_cannot_inherit_a_submitted_decision(self):
        self.approve()
        self.h.release()
        self.record()
        self.withdraw()
        work = self.review()
        self.h.case.claim_batch = "OTHER"
        with self.assertRaises(PermissionError):
            self.review(work["id"], "void")

    def test_missing_provenance_cannot_release_a_held_charge(self):
        self.approve()
        self.db.db.execute("DELETE FROM provenance")
        self.withdraw()
        with self.assertRaisesRegex(ValueError, "clinical"):
            self.h.release()

    def test_missing_provenance_blocks_release_even_without_a_notice(self):
        self.approve()
        self.db.db.execute("DELETE FROM provenance")
        with self.assertRaisesRegex(ValueError, "clinical"):
            self.h.release()

    def test_office_visit_uses_encounter_and_diagnoses_without_inventing_a_procedure(self):
        h = self.h
        h.case.chart_encounter_ref = "OC-MOCK-000001"
        h.case.charges[0]["procedure_code"] = "99213"
        h.case.place_of_service = "11"
        self.approve()
        refs = self.changes.support(self.link.link_id, DRAFT, 1)
        self.assertEqual([p["resource_type"] for p in refs], ["Condition", "Condition", "Encounter"])
        self.notice["payload"]["resource_refs"] = [{"id": "OC-MOCK-000001-DX-1",
                                                     "version": 1, "resource_type": "Condition"}]
        self.withdraw()
        with self.assertRaisesRegex(ValueError, "clinical"):
            h.release()

    def test_another_charge_under_the_same_link_cannot_supply_the_work_id(self):
        self.approve()
        self.h.release()
        self.record()
        original = self.h.case
        self.h.case = self.h.cases.OpenPracticeBillingCase(**case("SECOND"), charge_source="Chart",
                                                          flags={}, docstatus=0)
        self.approve()
        self.h.case = original
        self.withdraw()
        item = self.review()
        with self.assertRaises(PermissionError):
            self.h.case = self.h.cases.OpenPracticeBillingCase(**dict(original, name="SECOND", claim_batch=None))
            self.h.cases.review_clinical_change("SECOND", item["id"], "void")
        self.h.case = original
        self.assertIsNone(self.review()["decision"])

    def test_ended_link_prevents_a_new_read_at_release(self):
        self.approve()
        self.db.db.execute("UPDATE links SET state='revoked' WHERE link_id=?", (self.link.link_id,))
        with patch.object(chart, "read_mock_response", side_effect=AssertionError("read after revocation")):
            with self.assertRaisesRegex(ValueError, "clinical"):
                self.h.release()
        self.assertIsNone(self.h.snapshot)

    def test_denied_drafter_cannot_read_a_signed_response(self):
        self.trial.grant = replace(self.trial.grant, capabilities=self.trial.grant.capabilities - {CAPTURE})
        with patch.object(chart, "read_mock_response", side_effect=AssertionError("read without permission")):
            with self.assertRaisesRegex(ValueError, "clinical"):
                self.h.draft()
        self.assertFalse(self.db.db.execute("SELECT 1 FROM charges").fetchone())

    def test_hold_visible_on_a_saved_draft(self):
        self.h.draft()
        self.withdraw()
        self.assertEqual(self.review()["kind"], "hold")
        self.assertEqual(self.review()["actions"], ())
