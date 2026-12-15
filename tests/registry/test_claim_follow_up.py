"""EB-15, EB-16. Carry a staff decision into separate claim work without transmitting anything."""

from contextlib import nullcontext
from copy import deepcopy
from dataclasses import replace
from hashlib import sha256
import json
from unittest import TestCase, skipUnless
from unittest.mock import patch
from uuid import uuid4

from open_practice import mock_openchart as chart
from open_practice.registry.clinical_changes import CORRECT, REVIEW
from test_clinical_changes import CHANNEL, CLINICAL, DRAFT, PATIENT, REF, pointer
import test_clinical_release as desk


@skipUnless(PATIENT and CLINICAL, "requires pinned patient-link and clinical schemas")
class ClaimFollowUpTests(TestCase):
    def setUp(self):
        t = self.t = desk.ClinicalReleaseTests()
        t.setUp()
        self.addCleanup(t.doCleanups)
        self.h = t.h
        self.batch = t.h.batch
        t.approve()
        self.h.release()
        self.original = self.h.download()
        t.record()
        self.before = t.frozen()

    def request(self, action="void"):
        self.t.withdraw()
        work_id = self.t.review()["id"]
        self.assertEqual(self.t.review(work_id, action), {"status": "recorded"})
        return work_id

    def queue(self):
        return self.h.batches.claim_follow_ups(self.batch.name)

    def test_retry_keeps_one_work_item_after_restart(self):
        work_id = self.request()
        self.t.restart()
        self.assertEqual(self.t.review(work_id, "void"), {"status": "recorded"})
        with self.assertRaises(PermissionError):
            self.t.review(work_id, "correct")
        rows = self.queue()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["case"], DRAFT)
        self.assertEqual(rows[0]["action"], "void")
        self.assertEqual(self.t.frozen(), self.before)

    def test_invalid_upload_reference_cannot_support_a_decision(self):
        self.t.withdraw()
        work_id = self.t.review()["id"]
        self.batch.portal_reference = "DIFFERENT-TRANSMISSION"
        with self.assertRaises(PermissionError):
            self.t.review(work_id, "correct")

    def test_a_second_frozen_snapshot_with_the_same_bytes_is_not_the_submission(self):
        self.t.withdraw()
        work_id = self.t.review()["id"]
        self.batch.phi_snapshot_ref = self.h.snapshot.name = "substituted"
        with self.assertRaisesRegex(ValueError, "reconstructed"):
            self.h.download()
        with self.assertRaises(PermissionError):
            self.t.review(work_id, "void")

    def test_changed_chart_cannot_replace_the_original_diagnosis_or_acknowledgments(self):
        reports = self.t.acknowledge(self.original)
        saved = deepcopy(reports)
        msg = dict(self.t.notice, message_type=CORRECT, message_id=str(uuid4()), payload={
            "resource_refs": [pointer("Condition", "-DX-1", 2)], "supersedes": [pointer("Condition", "-DX-1")],
        })
        grant = replace(self.t.channels[CHANNEL], operation=CORRECT)
        with patch.dict(self.t.channels, {CHANNEL: grant}):
            self.t.changes.receive(CHANNEL, msg)
        work_id = self.t.review()["id"]
        self.t.review(work_id, "correct")
        self.t.restart()
        changed = chart.read_mock_response(REF)
        diagnosis = changed["payload"]["conditions"][0]
        diagnosis["version"] = 2
        diagnosis["code"]["code"] = "I10"
        with patch.object(chart, "read_mock_response", return_value=changed):
            row, = self.queue()
            self.assertEqual((row["case"], row["action"], row["submitted"]), (DRAFT, "correct", ["Z23"]))
            compared = self.h.batches.compare_submitted_diagnoses(DRAFT)
            self.assertEqual(compared, {"status": "changed", "submitted": ["Z23"], "current": ["I10"]})
        self.assertEqual(self.t.frozen(), self.before)
        self.assertEqual(reports, saved)
        self.assertEqual(self.h.download(), self.original)
        self.assertEqual(sha256(self.original).hexdigest(), self.batch.file_sha256)

    def test_rollback_when_adding_the_work_item_fails(self):
        self.t.withdraw()
        key = self.t.review()["id"]
        with patch.object(self.t.db, "add_follow_up", side_effect=RuntimeError("write failed")):
            with self.assertRaises(RuntimeError):
                self.t.review(key, "correct")
        self.t.restart()
        self.assertEqual(self.queue(), [])
        self.assertEqual(self.t.review()["actions"], ("correct", "void"))
        self.t.review(key, "correct")
        self.assertEqual(len(self.queue()), 1)

    def test_replay_after_lost_response_checks_the_current_staff_grant(self):
        key = self.request()
        self.t.trial.grant = replace(self.t.trial.grant, capabilities=self.t.trial.grant.capabilities - {REVIEW})
        with self.assertRaises(PermissionError):
            self.t.review(key, "void")
        with self.assertRaises(PermissionError):
            self.queue()

    def test_detached_or_unauthorized_reviewer_cannot_obtain_the_queue(self):
        self.request()
        for role in list(self.h.roles):
            self.h.roles.remove(role)
            with self.assertRaises(PermissionError):
                self.queue()
            self.h.roles.add(role)
        with patch.object(self.h.site.session, "user", "other@example.invalid"):
            with self.assertRaises(PermissionError):
                self.queue()
        self.t.db.db.execute("INSERT INTO staff VALUES ('practice','office','another',0)")
        with patch.object(self.t.trial, "grant", replace(self.t.trial.grant, roster_id="another")):
            self.assertEqual(self.queue(), [])
        self.t.db.db.execute("DELETE FROM staff WHERE owner='registrar-1'")
        with self.assertRaises(PermissionError):
            self.queue()

    def test_queue_read_rechecks_the_grant_before_returning_codes(self):
        self.request()
        original = self.h.batches._audited_payload
        def revoke(batch):
            payload = original(batch)
            self.t.trial.grant = replace(self.t.trial.grant, active=False)
            return payload
        with patch.object(self.h.batches, "_audited_payload", side_effect=revoke):
            with self.assertRaises(PermissionError):
                self.queue()

    def test_revocation_during_decision_rolls_back_both_records(self):
        self.t.withdraw()
        work_id = self.t.review()["id"]
        save = self.t.db.add_follow_up
        def revoke(fields):
            save(fields)
            self.t.trial.grant = replace(self.t.trial.grant, active=False)
        with patch.object(self.t.db, "add_follow_up", side_effect=revoke):
            with self.assertRaises(PermissionError):
                self.t.review(work_id, "void")
        self.assertIsNone(self.t.db.db.execute("SELECT decision FROM work").fetchone()[0])
        self.assertIsNone(self.t.db.db.execute("SELECT 1 FROM claim_follow_up").fetchone())

    def test_only_minimal_fields_leave_audited_read_and_no_chart_is_needed(self):
        self.request()
        self.t.restart()
        self.t.db.db.execute("UPDATE links SET state='revoked'")
        before = len(self.h.events)
        with patch.object(chart, "read_mock_response", side_effect=AssertionError("chart read")):
            row, = self.queue()
        self.assertEqual(set(row), {"case", "action", "requested_at", "reason", "submitted"})
        self.assertEqual(row["reason"], "withdrawn by the EHR")
        self.assertEqual(row["submitted"], ["Z23"])
        self.assertEqual(len(self.h.events), before + 1)
        self.assertEqual(self.h.events[-1]["file_sha256"], self.batch.file_sha256)
        self.assertTrue(self.h.site.flags.clinical_change_read)
        entry = self.t.db.db.execute("SELECT * FROM claim_follow_up").fetchone()
        for raw in (self.batch.portal_reference, self.batch.phi_snapshot_ref, REF, "Z23", "G0008"):
            self.assertNotIn(raw, json.dumps(dict(entry)))
        self.assertEqual(entry["batch"], self.batch.name)
        self.assertEqual(entry["outbound"], self.batch.file_sha256)
        self.assertEqual(entry["owner"], self.t.trial.grant.roster_id)
        self.assertEqual(entry["requested_at"], row["requested_at"])

    def test_tampered_acknowledgment_blocks_request_and_review(self):
        reports = self.t.acknowledge(self.original)
        self.t.withdraw()
        key = self.t.review()["id"]
        before = reports[0].report_sha256
        reports[0].report_sha256 = "0" * 64
        with self.assertRaises(PermissionError):
            self.t.review(key, "correct")
        self.assertIsNone(self.t.review()["decision"])
        reports[0].report_sha256 = before
        self.t.review(key, "correct")
        reports[1].report_sha256 = "0" * 64
        with self.assertRaises(PermissionError):
            self.queue()

    def test_event_action_and_digest_changes_are_never_displayed_as_valid(self):
        self.request()
        for column, value in (("action", "correct"), ("event", "other"), ("outbound", "0" * 64),
                              ("evidence", "1" * 64), ("requested_at", "later")):
            saved = self.t.db.db.execute("SELECT * FROM claim_follow_up").fetchone()[column]
            self.t.db.db.execute(f"UPDATE claim_follow_up SET {column}=?", (value,))
            with self.assertRaises(PermissionError):
                self.queue()
            self.t.db.db.execute(f"UPDATE claim_follow_up SET {column}=?", (saved,))

    def test_original_portal_reference_and_upload_digest_required_for_readback(self):
        self.request()
        for field, bad in (("portal_reference", "SYN-OTHER"), ("upload_file_sha256", "0" * 64),
                           ("file_sha256", "0" * 64), ("portal_reference", ""), ("docstatus", 0)):
            old = self.batch[field]
            self.batch[field] = bad
            with self.assertRaises(PermissionError):
                self.queue()
            self.batch[field] = old

    def test_another_encounter_for_the_same_link_cannot_inherit_work(self):
        self.request()
        self.h.case.chart_encounter_ref = "OC-MOCK-000001"
        with self.assertRaises(PermissionError):
            self.queue()

    def test_no_silent_success_if_decision_lost_the_separate_request(self):
        key = self.request()
        self.t.db.db.execute("DELETE FROM claim_follow_up")
        with self.assertRaises(PermissionError):
            self.t.review(key, "void")
        with self.assertRaises(PermissionError):
            self.queue()

    def test_direct_service_call_cannot_skip_the_desk_evidence_check(self):
        self.t.withdraw()
        key = self.t.review()["id"]
        self.batch.portal_reference = "OTHER"
        with self.assertRaises(PermissionError):
            self.t.changes.decide(self.t.link.link_id, key, "void")
        self.assertIsNone(self.t.review()["decision"])

    def test_role_loss_during_request_does_not_leave_claim_work(self):
        self.t.withdraw()
        key = self.t.review()["id"]
        save = self.t.db.add_follow_up
        def revoke(fields):
            save(fields)
            self.h.roles.remove("OpenPractice Billing Evidence")
        with patch.object(self.t.db, "add_follow_up", side_effect=revoke):
            with self.assertRaises(PermissionError):
                self.t.review(key, "correct")
        self.assertFalse(self.t.db.db.execute("SELECT 1 FROM claim_follow_up").fetchone())
        self.assertIsNone(self.t.db.db.execute("SELECT decision FROM work").fetchone()[0])

    def test_tampered_submission_after_request_cannot_report_a_valid_status_on_the_case(self):
        self.request()
        self.batch.portal_reference = "OTHER"
        with self.assertRaises(PermissionError):
            self.t.review()

    def test_receipts_may_arrive_after_request_and_never_enter_queue_data(self):
        self.request()
        before = self.queue()
        self.t.acknowledge(self.original)
        self.t.restart()
        self.assertEqual(self.queue(), before)
        self.assertEqual(self.batch.portal_result, "Accepted")
        self.assertEqual(self.t.frozen(), self.before)

    def test_distinct_connections_record_one_request_for_repeat_or_conflicting_actions(self):
        from concurrent.futures import ThreadPoolExecutor
        from copy import copy
        from threading import Barrier
        from open_practice.registry.clinical_changes import ClinicalChanges
        from open_practice.registry.context import RegistryAccessDenied
        from clinical_changes_fixture import ClinicalJournal

        self.t.withdraw()
        key = self.t.review()["id"]
        case = self.h.case
        binding = (DRAFT, case.clinical_review_sha256, self.batch.name, REF)
        receipt = self.h.batches.case_submission(case)
        start = Barrier(4, timeout=8)
        def attempt(action):
            journal = ClinicalJournal(self.t.trial.path, self.t.trial.tokens, self.t.channels)
            try:
                links = copy(self.t.changes.links)
                links.journal = journal
                service = ClinicalChanges(links, schema=CLINICAL, now=self.t.changes.now)
                start.wait()
                try:
                    service.decide(self.t.link.link_id, key, action, binding=binding, verify_upload=lambda: nullcontext(receipt))
                    return action
                except RegistryAccessDenied:
                    return "denied"
            finally:
                journal.db.close()

        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(attempt, ["correct", "void", "correct", "void"]))
        self.t.restart()
        row, = self.queue()
        self.assertCountEqual(results, [row["action"], row["action"], "denied", "denied"])
        self.assertEqual(self.t.review()["decision"], row["action"])
        self.assertEqual(self.t.frozen(), self.before)


@skipUnless(PATIENT and CLINICAL, "requires pinned patient-link and clinical schemas")
class SharedBatchTests(TestCase):
    def setUp(self):
        t = self.t = desk.ClinicalReleaseTests()
        t.setUp()
        self.addCleanup(t.doCleanups)
        h = t.h
        t.approve()
        first = h.case
        second = h.cases.OpenPracticeBillingCase(**desk.case("OPC-000000002"), charge_source="Chart",
                                                  flags={}, docstatus=0)
        second.chart_encounter_ref = "OC-MOCK-000001"
        second.charges[0].pop("procedure_ref")
        second.charges[0]["procedure_code"] = "99213"
        second.place_of_service = "11"
        h.case = second
        t.approve()
        cases = {c.name: c for c in (first, second)}
        def get_doc(kind=None, name=None, **values):
            if kind == "OpenPractice Billing Case":
                return cases[name]
            return h.get_doc(kind, name, **values)
        def get_all(kind, *, filters, fields):
            if filters.get("clinical_review_sha256"):
                return [desk.manual.Document({k: c.get(k) for k in fields}) for c in cases.values()]
            return []
        def link(kind, name, field, value):
            cases[name][field] = value
        h.site.get_doc = get_doc
        h.site.get_all = get_all
        h.site.db.set_value.side_effect = link
        h.batch.billing_cases.append(desk.manual.Document(billing_case=second.name))
        h.release()
        self.second = second
        self.outbound = h.download()
        t.record()

    def test_each_request_points_to_the_right_claim_and_the_right_submitted_diagnoses(self):
        t, h, second = self.t, self.t.h, self.second
        before = t.frozen()
        t.withdraw()
        self.assertEqual(h.cases.review_clinical_change(second.name), {"status": "none"})
        t.review(t.review()["id"], "void")
        item, = h.batches.claim_follow_ups(h.batch.name)
        self.assertEqual((item["case"], item["submitted"]), (DRAFT, ["Z23"]))
        t.notice["message_id"] = str(uuid4())
        t.notice["payload"]["resource_refs"] = [{"resource_type": "Encounter", "version": 1,
                                                  "id": second.chart_encounter_ref}]
        t.withdraw()
        other = h.cases.review_clinical_change(second.name)
        h.cases.review_clinical_change(second.name, other["id"], "correct")
        t.restart()
        rows = h.batches.claim_follow_ups(h.batch.name)
        self.assertEqual([(r["case"], r["action"], r["submitted"]) for r in rows],
                         [(DRAFT, "void", ["Z23"]), (second.name, "correct", ["E11.9", "I10"])])
        self.assertEqual(t.frozen(), before)

    def mixed(self):
        report = desk.response_277(self.outbound, summary_counts=True, rejected={self.second.name},
                                   payer_controls={DRAFT: "000017X"})
        return self.t.acknowledge(self.outbound, report=report)

    def results(self):
        return self.t.h.batches.claim_results(self.t.h.batch.name)

    def test_reopen_mixed_batch_from_the_frozen_pair_and_original_reports_only(self):
        h = self.t.h
        before = self.t.frozen()
        reports = self.mixed()
        original = deepcopy(reports)
        self.assertEqual(h.batch.portal_result, "Rejected")
        self.t.restart()
        h.site.db.get_values.return_value = list(reversed(deepcopy(reports)))
        with patch.object(chart, "read_mock_response", side_effect=AssertionError("unexpected chart read")):
            for _ in range(2):
                results = self.results()
                self.assertEqual(results, {"scope": "claim", "claims": [
                    {"case": DRAFT, "status": "Accepted", "payer_control": "000017X"},
                    {"case": self.second.name, "status": "Rejected", "payer_control": None},
                ]})
        self.assertTrue(h.site.flags.claim_result_read)
        self.assertEqual([r["file_sha256"] for r in h.events[-2:]], [h.batch.file_sha256] * 2)
        self.assertEqual(len(h.events), 3)
        self.assertEqual(self.t.frozen(), before)
        self.assertEqual(list(reversed(h.site.db.get_values.return_value)), original)

    def test_reopen_preserves_acceptance_but_withholds_a_number_shared_with_an_ambiguous_case(self):
        from open_practice.tests.test_novitas_ack import rewrap

        before = self.t.frozen()
        raw = desk.response_277(self.outbound, summary_counts=True,
                                payer_controls={DRAFT: "000017X", self.second.name: "000018Y"})
        report = rewrap(self.outbound, raw.replace(b"REF*1K*000018Y~", b"REF*1K*000018Y~REF*1K*000017X~"))
        saved = self.t.acknowledge(self.outbound, report=report)
        original = deepcopy(saved)
        self.t.restart()
        self.t.h.site.db.get_values.return_value = list(reversed(saved))
        for _ in range(2):
            self.assertEqual(self.results(), {"scope": "claim", "claims": [
                {"case": DRAFT, "status": "Accepted", "payer_control": None},
                {"case": self.second.name, "status": "Accepted", "payer_control": None},
            ]})
        self.assertEqual(self.t.frozen(), before)
        self.assertEqual(saved, original)

    def test_reopen_withholds_a_payer_number_shared_by_accepted_and_rejected_claims(self):
        before = self.t.frozen()
        raw = desk.response_277(self.outbound, summary_counts=True, rejected={self.second.name},
                                payer_controls={DRAFT: "000017X", self.second.name: "000017X"})
        saved = self.t.acknowledge(self.outbound, report=raw)
        original = deepcopy(saved)
        self.t.restart()
        self.t.h.site.db.get_values.return_value = list(reversed(saved))
        for _ in range(2):
            self.assertEqual(self.results(), {"scope": "claim", "claims": [
                {"case": DRAFT, "status": "Accepted", "payer_control": None},
                {"case": self.second.name, "status": "Rejected", "payer_control": None},
            ]})
        self.assertEqual(self.t.frozen(), before)
        self.assertEqual(saved, original)

    def unassigned_report(self, *, rejected=()):
        from open_practice.tests.test_novitas_ack import rewrap

        raw = desk.response_277(self.outbound, summary_counts=True, rejected=rejected)
        trace = f"TRN*2*{self.second.name}~".encode("ascii")
        orphan = b"SVC*HC:99213*25*0***1~STC*A7:21*20261126*U~"
        self.assertEqual(raw.count(trace), 1)
        return rewrap(self.outbound, raw.replace(trace, orphan + trace))

    def test_unassigned_rejection_leaves_the_999_intact_for_a_corrected_report(self):
        from base64 import b64encode

        h = self.t.h
        before = self.t.frozen()
        original = desk.response_999(self.outbound, transaction=True)
        invalid = self.unassigned_report()
        with self.assertRaisesRegex(ValueError, "precedes its claim trace"):
            self.t.acknowledge(self.outbound, report=invalid)
        saved = h.site.db.get_values.return_value
        file_report, = deepcopy(saved)
        self.assertEqual(file_report.report_sha256, sha256(original).hexdigest())
        self.assertEqual(file_report.report_base64, b64encode(original).decode("ascii"))
        self.assertEqual((file_report.report_type, h.batch.file_ack, h.batch.claim_ack, h.batch.portal_result),
                         ("999", "Accepted", "Pending", "Awaiting acknowledgments"))
        with self.assertRaises(ValueError):
            self.results()

        rejected = {self.second.name}
        raw = desk.response_277(self.outbound, summary_counts=True, rejected=rejected, service_rejected=rejected)
        corrected = raw.replace(b"SVC*HC:G0008*", b"SVC*HC:99213*")
        self.assertIn(b"SVC*HC:99213*", corrected.split(f"TRN*2*{self.second.name}~".encode("ascii"))[1])
        h.batches.record_novitas_acknowledgment(h.batch.name, b64encode(corrected).decode("ascii"))
        self.t.restart()
        self.assertEqual(self.results(), {"scope": "claim", "claims": [
            {"case": DRAFT, "status": "Accepted", "payer_control": None},
            {"case": self.second.name, "status": "Rejected", "payer_control": None},
        ]})
        self.assertEqual(h.batch.portal_result, "Rejected")
        self.assertEqual(len(saved), 2)
        self.assertEqual(saved[0], file_report)
        self.assertEqual(saved[1].report_sha256, sha256(corrected).hexdigest())
        self.assertEqual(self.t.frozen(), before)

    def prepare_upgrade(self):
        from open_practice.patches.review_accepted_277ca import execute

        h = self.t.h
        get_all = h.site.get_all

        def candidates(kind, *, filters, **kwargs):
            if kind != "OpenPractice Claim Batch":
                return get_all(kind, filters=filters, **kwargs)
            self.assertEqual(kwargs, {"pluck": "name"})
            for key, value in filters.items():
                allowed = value[1] if isinstance(value, list) and value[0] == "in" else [value]
                if h.batch[key] not in allowed:
                    return []
            return [h.batch.name]

        def write(kind, name, fields, *, update_modified):
            self.assertEqual((kind, name, update_modified), ("OpenPractice Claim Batch", h.batch.name, False))
            self.assertEqual(fields, {"claim_ack": "Review required", "portal_result": "Review required"})
            h.batch.update(fields)

        h.site.get_all = candidates
        update = self.enterContext(patch.object(h.site.db, "set_value", side_effect=write))

        def run():
            def retained(kind, filters, fields, *, as_dict, for_update):
                self.assertEqual(kind, "OpenPractice Claim Acknowledgment")
                self.assertEqual(filters, {"submission": h.batch.name, "report_type": "277CA"})
                self.assertTrue(as_dict and for_update)
                return [desk.manual.Document({k: r[k] for k in fields}) for r in reports if r.report_type == "277CA"]

            def summary(kind, name, fields, *, as_dict, for_update):
                self.assertEqual((kind, name), ("OpenPractice Claim Batch", h.batch.name))
                self.assertTrue(as_dict and for_update)
                self.assertTrue({"frozen_billing", "phi_snapshot_ref"}.isdisjoint(fields))
                return desk.manual.Document({k: h.batch[k] for k in fields})

            reports = h.site.db.get_values.return_value
            with (
                patch.object(h.site.db, "get_values", side_effect=retained),
                patch.object(h.site.db, "get_value", side_effect=summary),
                patch.object(h.site, "get_doc", side_effect=AssertionError("unexpected document load")),
                patch.object(h.batches, "_read_frozen_pair", side_effect=AssertionError("unexpected 837P reconstruction")),
            ):
                execute()

        return run, update

    def check_historical_rejection(self, rejected):
        from base64 import b64encode

        h = self.t.h
        before = self.t.frozen()
        good = desk.response_277(self.outbound, summary_counts=True, rejected=rejected)
        saved = self.t.acknowledge(self.outbound, report=good)
        execute, update = self.prepare_upgrade()
        execute()
        update.assert_not_called()
        # Recreate a report stored by the previous reader with its real digest.
        invalid = self.unassigned_report(rejected=rejected)
        saved[1].update(report_base64=b64encode(invalid).decode("ascii"), report_sha256=sha256(invalid).hexdigest())
        original = deepcopy(saved)
        execute()
        execute()
        update.assert_called_once()
        self.t.restart()
        self.assertEqual((h.batch.file_ack, h.batch.claim_ack, h.batch.portal_result),
                         ("Accepted", "Review required", "Review required"))
        with self.assertRaisesRegex(ValueError, "inconsistent"):
            self.results()
        self.assertEqual(saved, original)
        self.assertEqual(self.t.frozen(), before)

    def test_upgrade_flags_unverifiable_acceptance_without_changing_evidence(self):
        self.check_historical_rejection(set())

    def test_upgrade_checks_mixed_outcomes_too(self):
        self.check_historical_rejection({DRAFT})

    def test_resave_cannot_reaccept_a_batch_with_the_wrong_claim_count(self):
        h = self.t.h
        saved = self.t.acknowledge(self.outbound)
        original = deepcopy(saved)
        execute, update = self.prepare_upgrade()
        h.batch.claim_count = 3
        execute()
        update.assert_called_once()
        with self.assertRaisesRegex(ValueError, "inconsistent"):
            h.batch.save()
        self.assertEqual((h.batch.claim_ack, h.batch.portal_result), ("Review required", "Review required"))
        self.assertEqual(saved, original)

    def test_277ca_requires_the_original_pair_transmission_and_both_reports(self):
        h = self.t.h
        saved = self.mixed()
        for change in ({"portal_reference": "OTHER"}, {"upload_file_sha256": "0" * 64},
                       {"claim_count": 3}, {"docstatus": 0}, {"claim_ack": "Accepted"}):
            with self.subTest(change=change), patch.dict(h.batch, change):
                with self.assertRaises((PermissionError, ValueError)):
                    self.results()
        for change in ({"report_base64": saved[0].report_base64}, {"report_sha256": "0" * 64},
                       {"portal_reference": "OTHER"}, {"outbound_sha256": "1" * 64}, {"scope": "provider"}):
            with self.subTest(change=change), patch.dict(saved[1], change), self.assertRaises(ValueError):
                self.results()
        for invalid in (saved[:1], saved[1:], saved + saved):
            h.site.db.get_values.return_value = invalid
            with self.assertRaises(ValueError):
                self.results()
        h.site.db.get_values.return_value = saved
        with patch.dict(h.snapshot, frozen_phi="{}"), self.assertRaises(ValueError):
            self.results()

    def test_read_checks_both_roles_and_every_case_before_releasing_any_result(self):
        h = self.t.h
        self.mixed()
        for role in list(h.roles):
            h.roles.remove(role)
            with self.assertRaises(PermissionError):
                self.results()
            h.roles.add(role)
        with patch.object(type(self.second), "check_permission", side_effect=PermissionError):
            with self.assertRaises(PermissionError):
                self.results()
        with patch.dict(self.second, claim_batch="BATCH-OTHER"), self.assertRaises(PermissionError):
            self.results()
        with patch.object(h.batches, "_require_frozen_registry_access", side_effect=PermissionError):
            with self.assertRaises(PermissionError):
                self.results()

    def test_batch_rejection_displays_scope_without_blaming_the_individual_cases(self):
        report = desk.response_277(self.outbound, provider_rejection=True, summary_counts=True)
        self.t.acknowledge(self.outbound, report=report)
        execute, update = self.prepare_upgrade()
        execute()
        update.assert_not_called()
        self.assertEqual(self.results(), {"scope": "provider", "claims": []})

    def test_matching_999_alone_does_not_establish_claim_results(self):
        with self.assertRaises(ValueError):
            self.results()
        saved = self.mixed()
        self.t.h.site.db.get_values.return_value = saved[:1]
        with self.assertRaises(ValueError):
            self.results()
