"""Signed corrections bind a verified predecessor to its own submitted case only."""

from contextlib import closing
from dataclasses import replace
from pathlib import Path
from secrets import token_bytes
import sqlite3
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from uuid import uuid4

from open_practice.claim_corrections import correction_work, requested_cases
from open_practice.claim_follow_up import Submission
from open_practice.clinical_facts import Receiver
from open_practice.ehr_history import fingerprint
from open_practice.ehr_wire import Channel, CONTRACT, CORRECT, PINS, RETRACT, identity, pointer
from open_practice.mock_openchart import read_mock_response
from open_practice.registry.context import RegistryAccessDenied, RegistryActor


ENC = "OC-MOCK-000001"


class SignedCorrectionTests(TestCase):
    def setUp(self):
        self.path = Path(self.enterContext(TemporaryDirectory())) / "ledger.sqlite"
        self.peer = Channel("SYN", "openchart-test", "openpractice-test", str(uuid4()), "SYN-P", "BILLING-TEST-000001",
                            token_bytes(32), lambda: "active", "2.0", PINS["2.0"])
        self.payload = read_mock_response(ENC)["payload"]
        self.old = pointer("Condition", self.payload["conditions"][0])
        self.new = dict(self.old, version=2)
        self.notice = self.message(CORRECT, dict(resource_refs=[self.new], supersedes=[self.old]))
        self.event = self.notice["message_id"]
        self.case = SimpleNamespace(name="CASE-A", chart_revision=self.read().revision)
        self.receipt = Submission.recorded("Batch-A", "a" * 64, "snapshot", "upload")
        self.user = "assigned"
        self.actor = RegistryActor("roster", "party", "biller", "practice", "office")

    def message(self, kind, payload):
        return dict(contract=CONTRACT, contract_version="2.0", message_id=str(uuid4()),
                    issued_at="2026-12-01T12:00:00Z", issuer=self.peer.chart, link_id=self.peer.link,
                    subject=self.peer.subject, message_type=kind, payload=payload)

    def read(self):
        def exchange(request):
            nonce = self.peer.unpack("read", request)["nonce"]
            return self.peer.pack("response/" + nonce, self.message("facts.result", self.payload))
        return Receiver(self.peer, self.path).read(exchange, ENC)

    def send(self, notice=None):
        message = notice or self.notice
        reply = Receiver(self.peer, self.path).receive(self.peer.pack("notify", message))
        return self.peer.unpack("receipt/" + message["message_id"], reply)

    def sql(self, query, args=()):
        with closing(sqlite3.connect(self.path)) as db, db:
            return db.execute(query, args).fetchall()

    def work(self, **kwargs):
        with closing(sqlite3.connect(self.path)) as db, db:
            return correction_work(db, self.peer, self.case, self.receipt, self.user, self.actor, **kwargs)

    def test_dated_exact_pointer_receipt_survives_restart_and_replay(self):
        self.assertIsNone(self.work())
        reply = self.send()
        self.assertEqual(reply, {"action": "read_corrected_facts", "count": 1})
        row, = self.sql("""SELECT t.scope,t.ref,t.successor,r.issuer,r.event,r.accepted
                            FROM correction_targets t JOIN receipts r
                            ON t.issuer=r.issuer AND t.event=r.event AND t.digest=r.content""")
        self.assertEqual(row[:5], (self.peer.scope, fingerprint(identity(self.old)), fingerprint(identity(self.new)),
                                   fingerprint([self.peer.tenant, self.peer.chart]), self.event))
        self.assertTrue(row[5].endswith("+00:00"))
        first = self.work()
        self.assertEqual(first["actions"], ["correct"])
        self.assertEqual(self.send(), reply)
        self.assertEqual(self.work(), first)
        self.assertEqual(self.sql("SELECT count(*) FROM correction_targets"), [(1,)])
        self.assertEqual(self.sql("SELECT count(*) FROM correction_requests"), [(0,)])
        self.sql("UPDATE receipts SET content='wrong'")
        self.assertIsNone(self.work())

    def test_unconfirmed_delivery_has_no_staff_effect(self):
        newer = dict(self.new, version=3)
        packet = self.message(CORRECT, dict(resource_refs=[newer], supersedes=[self.new]))
        self.assertTrue(self.send(packet)["retry"])
        self.assertEqual(self.sql("SELECT count(*) FROM correction_targets"), [(0,)])
        self.assertIsNone(self.work())

    def test_failure_after_receipt_rolls_back_hold_and_index(self):
        self.sql("""CREATE TRIGGER stop_index BEFORE INSERT ON correction_targets
                    BEGIN SELECT RAISE(ABORT,'test failure'); END""")
        with self.assertRaises(sqlite3.IntegrityError):
            self.send()
        self.assertEqual(self.sql("SELECT count(*) FROM receipts"), [(0,)])
        self.assertEqual(self.sql("SELECT count(*) FROM correction_targets"), [(0,)])
        self.assertTrue(Receiver(self.peer, self.path).eligible(self.old))
        self.sql("DROP TRIGGER stop_index")
        self.send()
        self.assertFalse(Receiver(self.peer, self.path).eligible(self.old))
        self.assertEqual(self.work()["actions"], ["correct"])

    def test_unrelated_revision_scope_and_claim_cannot_reuse_request(self):
        self.send()
        key = self.work()["id"]
        with self.assertRaises(RegistryAccessDenied):
            self.work(work_id=key, action="void")
        self.case.name = "CASE-B"
        with self.assertRaises(RegistryAccessDenied):
            self.work(work_id=key, action="correct")
        self.case.chart_revision = "unrelated"
        self.assertIsNone(self.work())
        self.case.chart_revision = self.sql("SELECT revision FROM evidence LIMIT 1")[0][0]
        self.peer = replace(self.peer, link=str(uuid4()))
        self.assertIsNone(self.work())

    def test_withdrawal_after_display_invalidates_correction_only_choice(self):
        self.send()
        key = self.work()["id"]
        self.send(self.message(RETRACT, dict(resource_refs=[self.old], retraction_reason="withdrawn")))
        with self.assertRaises(RegistryAccessDenied):
            self.work(work_id=key, action="correct")
        self.assertEqual(self.sql("SELECT count(*) FROM correction_requests"), [(0,)])

    def site_review(self):
        import test_manual_release as manual
        from signed_site_fixture import SiteReview

        self.send()
        h = manual.ManualReleaseTests()
        self.addCleanup(h.doCleanups)
        h.setUp()
        h.use_exchange()
        h.case.update(chart_encounter_ref=ENC, charge_source="Chart")
        h.reader.return_value = replace(h.reader.return_value, revision=self.case.chart_revision)
        h.draft()
        h.submit()
        h.release()
        h.batch.update(portal_reference="synthetic-upload", upload_file_sha256=h.batch.file_sha256)
        return SiteReview(h, self.peer, self.path)

    def test_site_decision_and_batch_readback(self):
        site = self.site_review()
        h = site.h
        original = h.download()
        view = site.review()
        self.assertEqual(view["actions"], ["correct"])
        self.assertEqual(site.queue(), [])
        with self.assertRaises(PermissionError):
            site.review(work_id=view["id"], action="void")
        self.assertEqual(site.saved(), [])
        request = dict(work_id=view["id"], action="correct")
        self.assertEqual(site.review(**request), {"status": "recorded"})
        rows = site.saved()
        self.assertEqual(len(rows), 1)
        self.assertEqual(site.review(**request), {"status": "recorded"})
        self.assertEqual(site.saved(), rows)
        self.assertEqual(site.review()["decision"], "correct")
        item, = site.queue()
        self.assertEqual(item, dict(case=h.case.name, requested_at=rows[0][-1], action="correct",
                                    reason="corrected", submitted=["Z23"]))
        self.assertEqual(h.download(), original)

    def test_site_rechecks_on_commit_and_rejects_stale_uploads(self):
        site = self.site_review()
        h = site.h
        request = dict(work_id=site.review()["id"], action="correct")
        site.gate.current.side_effect = ValueError("revoked")
        with self.assertRaises(PermissionError):
            site.review(**request)
        self.assertEqual(site.saved(), [])
        site.gate.current.side_effect = None
        h.batch.portal_reference = "another-upload"
        with self.assertRaises(PermissionError):
            site.review(**request)
        self.assertEqual(site.saved(), [])
        h.batch.upload_file_sha256 = "x" * 64
        with self.assertRaises(PermissionError):
            site.review(**request)
        self.assertEqual(site.saved(), [])

    def test_site_assignment_and_live_session_required(self):
        site = self.site_review()
        h = site.h
        request = dict(work_id=site.review()["id"], action="correct")
        for field, value in (("practice_id", "other"), ("roster_id", "other"), ("office_id", "other")):
            with self.subTest(field=field):
                prior = site.route[field]
                site.route[field] = value
                with self.assertRaises(PermissionError):
                    site.review(**request)
                site.route[field] = prior
        site.kind = "integration"
        with self.assertRaises(PermissionError):
            site.review(**request)
        site.kind = "human"
        site.grants.remove("billing.claim.review")
        with self.assertRaises(PermissionError):
            site.review(**request)
        site.grants.add("billing.claim.review")
        h.site.local.request.cookies.clear()
        with self.assertRaises(PermissionError):
            site.review(**request)
        self.assertEqual(site.saved(), [])

    def test_site_request_does_not_move_to_another_reviewer_or_case(self):
        site = self.site_review()
        h = site.h
        site.review(work_id=site.review()["id"], action="correct")
        site.route["roster_id"] = "someone-else"
        with self.assertRaises(PermissionError):
            site.queue()
        site.route["roster_id"] = "assigned"
        h.case.chart_revision = "another-revision"
        with self.assertRaises(PermissionError):
            site.queue()
        self.assertEqual(len(site.saved()), 1)

    def test_withdrawn_replacement_invalidates_the_pending_selection(self):
        self.send()
        key = self.work()["id"]
        self.send(self.message(RETRACT, dict(resource_refs=[self.new], retraction_reason="withdrawn")))
        with self.assertRaises(RegistryAccessDenied):
            self.work(work_id=key, action="correct")
        self.assertEqual(self.sql("SELECT count(*) FROM correction_requests"), [(0,)])

    def test_saved_request_requires_a_timestamp_and_valid_work_id(self):
        self.send()
        request = dict(work_id=self.work()["id"], action="correct")
        self.work(**request)
        self.sql("UPDATE correction_requests SET work=?", ("b" * 64,))
        with self.assertRaises(RegistryAccessDenied):
            self.work()
        self.sql("UPDATE correction_requests SET work=?, requested=NULL", (request["work_id"],))
        with self.assertRaises(RegistryAccessDenied):
            self.work(**request)
        self.sql("UPDATE correction_requests SET requested='2026-12-01T01:02:03+00:00',work='invalid'")
        with self.assertRaises(RegistryAccessDenied):
            self.work()

    def test_site_action_requires_designation_and_actual_upload(self):
        from unittest.mock import Mock
        from open_practice.ehr_admission import pair_id

        site = self.site_review()
        case = site.h.case
        case.set_onload = Mock()
        site.route["roster_id"] = "other"
        case.onload()
        site.route["roster_id"] = "assigned"
        site.h.batch.portal_reference = None
        case.onload()
        case.set_onload.assert_not_called()
        site.h.batch.portal_reference = "synthetic-upload"
        site.grants.remove("patient.read")
        case.onload()
        with self.assertRaises(PermissionError):
            site.review()
        site.grants.add("patient.read")
        site.conn.execute("INSERT INTO ehr_revoked VALUES(?,?)", (pair_id(site.cfg), self.peer.link))
        case.onload()
        with self.assertRaises(PermissionError):
            site.review()
        case.set_onload.assert_not_called()
        site.conn.execute("DELETE FROM ehr_revoked")
        case.onload()
        case.set_onload.assert_called_once_with("signed_claim_review", True)

    def test_site_practice_lock_precedes_case_and_batch_locks(self):
        from unittest.mock import patch

        site = self.site_review()
        h = site.h
        locks = []

        def document(kind=None, *args, **kw):
            if kw.get("for_update"):
                locks.append(kind)
            return h.get_doc(kind, *args, **kw)

        for module in (h.batches, h.cases):
            self.enterContext(patch.object(module, "lock_billing_practice", lambda: locks.append("practice")))
        self.enterContext(patch.object(h.site, "get_doc", document))
        site.review()
        self.assertEqual(locks[:3], ["practice", "OpenPractice Billing Case", "OpenPractice Claim Batch"])
        locks.clear()
        site.queue()
        self.assertEqual(locks[:2], ["practice", "OpenPractice Claim Batch"])
        locks.clear()
        with self.assertRaises(ValueError):
            h.batches.claim_results(h.batch.name)
        self.assertEqual(locks[:2], ["practice", "OpenPractice Claim Batch"])
        locks.clear()
        with self.assertRaises(PermissionError):
            h.batches.record_novitas_acknowledgment(h.batch.name, "")
        self.assertEqual(locks[:2], ["practice", "OpenPractice Claim Batch"])

    def test_exact_retry_preserves_original_decision_and_upload(self):
        self.send()
        item = self.work()
        request = dict(work_id=item["id"], action="correct")
        saved = self.work(**request)
        self.assertEqual(saved["decision"], "correct")
        self.assertEqual(saved["actions"], [])
        self.assertEqual(self.work(**request), saved)
        self.assertEqual(self.sql("SELECT count(*) FROM correction_requests"), [(1,)])
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(requested_cases(db, self.receipt, self.user), {fingerprint(self.case.name)})
            self.assertEqual(requested_cases(db, self.receipt, "other"), set())
        self.receipt = replace(self.receipt, evidence="changed")
        with self.assertRaises(RegistryAccessDenied):
            self.work(**request)
