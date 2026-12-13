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
from open_practice.ehr_wire import Channel, CONTRACT, CORRECT, PINS, RETRACT, Refused, identity, pointer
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

    def withdraw(self, *refs, reason="withdrawn"):
        return self.message(RETRACT, dict(resource_refs=list(refs or [self.old]), retraction_reason=reason))

    def test_withdrawn_exact_target_can_be_voided_once_after_reply_retirement(self):
        message = self.withdraw()
        first = self.send(message)
        before = self.work()
        self.assertEqual(before["actions"], ["correct", "void"])
        self.assertEqual(self.send(message), first)
        self.assertEqual(self.sql("SELECT count(*) FROM withdrawal_targets"), [(1,)])
        self.sql("""UPDATE receipts SET outcome='{"action":"outcome_retired"}'""")
        self.assertEqual(self.send(message), {"action": "outcome_retired"})
        self.assertEqual(self.work(), before)
        request = dict(work_id=before["id"], action="void")
        saved = self.work(**request)
        self.assertEqual(saved["decision"], "void")
        self.assertEqual(self.work(**request), saved)
        with self.assertRaises(RegistryAccessDenied):
            self.work(**dict(request, action="correct"))
        self.send(self.withdraw())
        self.assertEqual(self.work(), saved)
        self.sql("UPDATE withdrawal_choices SET choice='correct'")
        with self.assertRaises(RegistryAccessDenied):
            self.work()
        self.sql("DELETE FROM withdrawal_choices")
        with self.assertRaises(RegistryAccessDenied):
            self.work()

    def test_later_read_preserves_its_own_guard_while_an_earlier_target_is_pending(self):
        self.path = self.path.with_name("unread.sqlite")
        receiver = Receiver(self.peer, self.path)
        other = pointer("Condition", self.payload["conditions"][1])

        def second(request):
            self.send(self.withdraw(other))
            nonce = self.peer.unpack("read", request)["nonce"]
            return self.peer.pack("response/" + nonce, self.message("facts.result", self.payload))

        def first(request):
            self.send(self.withdraw())
            self.assertIsNone(receiver.read(second, ENC))
            nonce = self.peer.unpack("read", request)["nonce"]
            empty = self.message("facts.result", {"result": "no_billable_facts"})
            return self.peer.pack("response/" + nonce, empty)

        self.assertIsNone(receiver.read(first, ENC))
        self.assertEqual(self.sql("SELECT ref FROM unresolved_withdrawals"), [(fingerprint(identity(self.old)),)])
        self.assertIsNone(self.read())
        self.assertTrue(receiver.eligible(self.old))
        self.assertFalse(receiver.eligible(other))
        self.assertEqual(self.sql("SELECT count(*) FROM evidence"), [(0,)])

    def test_later_read_cannot_bill_during_an_earlier_unresolved_withdrawal(self):
        # The target was never read. Only the earlier request can prove membership.
        self.path = self.path.with_name("unread.sqlite")
        receiver = Receiver(self.peer, self.path)

        def first(request):
            self.assertEqual(self.send(self.withdraw())["count"], 0)
            self.assertIsNone(self.read())
            self.assertFalse(receiver.eligible(self.old))
            nonce = self.peer.unpack("read", request)["nonce"]
            return self.peer.pack("response/" + nonce, self.message("facts.result", self.payload))

        self.assertIsNone(receiver.read(first, ENC))
        self.assertFalse(receiver.eligible(self.old))
        self.assertIsNone(self.read())
        self.assertEqual(self.sql("SELECT count(*) FROM evidence"), [(0,)])

    def test_later_read_recovers_if_earlier_read_did_not_confirm_target(self):
        self.path = self.path.with_name("unread.sqlite")

        def first(request):
            self.send(self.withdraw())
            self.assertIsNone(self.read())
            nonce = self.peer.unpack("read", request)["nonce"]
            empty = self.message("facts.result", {"result": "no_billable_facts"})
            return self.peer.pack("response/" + nonce, empty)

        self.assertIsNone(Receiver(self.peer, self.path).read(first, ENC))
        self.assertEqual(self.sql("SELECT count(*) FROM unresolved_withdrawals"), [(1,)])
        self.assertIsNotNone(self.read())
        self.assertTrue(Receiver(self.peer, self.path).eligible(self.old))

    def test_withdrawing_one_successor_keeps_an_independent_correction(self):
        prior = pointer("Condition", self.payload["conditions"][1])
        self.send()
        self.send(self.message(CORRECT, dict(resource_refs=[dict(prior, version=2)], supersedes=[prior])))
        key = self.work()["id"]
        self.send(self.withdraw(self.new))
        current = self.work()
        self.assertIsNotNone(current)
        self.assertEqual(current["actions"], ["correct"])
        self.assertNotEqual(current["id"], key)
        with self.assertRaises(RegistryAccessDenied):
            self.work(work_id=key, action="correct")
        self.assertEqual(self.work(work_id=current["id"], action="correct")["decision"], "correct")

    def test_only_the_submitted_version_of_the_same_case_can_offer_a_void(self):
        self.send(self.withdraw(dict(self.old, id="not-this-condition")))
        self.assertIsNone(self.work())
        self.assertEqual(self.sql("SELECT count(*) FROM withdrawal_targets"), [(0,)])
        self.send()
        self.send(self.withdraw(self.new))
        self.assertIsNone(self.work())
        self.send(self.withdraw())
        request = dict(work_id=self.work()["id"], action="void")
        self.case.name = "another-case"
        with self.assertRaises(RegistryAccessDenied):
            self.work(**request)
        self.case.chart_revision = "other-revision"
        self.assertIsNone(self.work())

    def test_withdrawal_cannot_replace_a_recorded_correction(self):
        self.send()
        decision = self.work(work_id=self.work()["id"], action="correct")
        self.send(self.withdraw())
        self.assertEqual(self.work(), decision)
        with self.assertRaises(RegistryAccessDenied):
            self.work(work_id=decision["id"], action="void")

    def test_withdrawal_needs_authenticated_receipt_and_bound_target(self):
        self.send(self.withdraw())
        self.sql("UPDATE receipts SET content='wrong'")
        with self.assertRaises(RegistryAccessDenied):
            self.work()
        self.sql("DELETE FROM withdrawal_targets")
        with self.assertRaises(RegistryAccessDenied):
            self.work()

    def test_withdrawal_index_failure_rolls_back_the_receipt_and_hold(self):
        self.sql("""CREATE TRIGGER stop_index BEFORE INSERT ON withdrawal_targets
                    BEGIN SELECT RAISE(ABORT,'test failure'); END""")
        message = self.withdraw()
        with self.assertRaises(sqlite3.IntegrityError):
            self.send(message)
        self.assertTrue(Receiver(self.peer, self.path).eligible(self.old))
        self.assertEqual(self.sql("SELECT count(*) FROM receipts"), [(0,)])
        self.sql("DROP TRIGGER stop_index")
        self.send(message)
        self.assertEqual(self.work()["reason"], "withdrawn")

    def test_withdrawal_precedence_invalidates_stale_choice_and_preserves_neutral_reason(self):
        self.send(self.withdraw(reason="entered_in_error"))
        old = self.work()
        self.assertEqual(old["reason"], "entered_in_error")
        self.send(self.withdraw(reason="withdrawn"))
        self.assertEqual(self.work()["reason"], "withdrawn")
        with self.assertRaises(RegistryAccessDenied):
            self.work(work_id=old["id"], action="void")

    def site_review(self, notice=None, *, source="Chart", deliver=True):
        import test_manual_release as manual
        from signed_site_fixture import SiteReview

        if deliver:
            self.send(notice)
        h = manual.ManualReleaseTests()
        self.addCleanup(h.doCleanups)
        h.setUp()
        h.use_exchange()
        h.case.update(chart_encounter_ref=ENC, charge_source=source)
        h.reader.return_value = replace(h.reader.return_value, revision=self.case.chart_revision)
        h.draft()
        h.submit()
        h.release()
        h.batch.update(portal_reference="synthetic-upload", upload_file_sha256=h.batch.file_sha256)
        return SiteReview(h, self.peer, self.path)

    def test_site_withdrawal_choice_rolls_back_and_reopens_only_the_final_decision(self):
        site = self.site_review(self.withdraw(reason="entered_in_error"))
        view = site.review()
        self.assertEqual(view["actions"], ["correct", "void"])
        req = dict(action="void", work_id=view["id"])
        site.gate.current.side_effect = ValueError("denied")
        with self.assertRaises(PermissionError):
            site.review(**req)
        self.assertEqual(site.saved(), [])
        self.assertEqual(site.conn.execute("SELECT * FROM ehr_withdrawal_choices").fetchall(), [])
        site.gate.current.side_effect = None
        self.assertEqual(site.review(**req), {"status": "recorded"})
        self.assertEqual(site.review(**req), {"status": "recorded"})
        with self.assertRaises(PermissionError):
            site.review(**dict(req, action="correct"))
        item, = site.queue()
        self.assertEqual(item["action"], "void")
        self.assertEqual(item["reason"], "entered_in_error")
        self.assertEqual(item["submitted"], ["Z23"])
        self.assertEqual(site.review()["actions"], [])

    def test_drain_accepts_listed_legacy_union_but_still_checks_the_wire_version(self):
        site = self.site_review(deliver=False)
        peer = replace(self.peer, version="1.0", pin=PINS["1.0"])
        visit = pointer("Encounter", self.payload["encounter"])
        message = dict(self.withdraw(visit), contract_version="1.0")
        message["payload"].update(supersedes=[self.old, self.old])
        reply = site.deliver(peer, message, phase="drain")
        self.assertEqual(reply["count"], 2)
        self.assertEqual(site.deliver(peer, message, phase="drain"), reply)
        self.assertEqual(site.conn.execute("SELECT count(*) FROM ehr_withdrawal_targets").fetchone(), (2,))
        self.assertEqual(site.review()["actions"], ["correct", "void"])
        site.conn.commit()
        invalid = dict(message, contract_version="2.0")
        with self.assertRaisesRegex(Refused, "schema_invalid"):
            site.deliver(self.peer, invalid, phase="drain")

    def test_legacy_extra_pointer_has_durable_review_and_no_guard(self):
        site = self.site_review(deliver=False)
        peer = replace(self.peer, version="1.0", pin=PINS["1.0"])
        visit = pointer("Encounter", self.payload["encounter"])
        message = dict(self.withdraw(reason="entered_in_error"), contract_version="1.0")
        message["payload"].update(supersedes=[visit, visit])
        reply = site.deliver(peer, message)
        self.assertEqual(reply["count"], 1)
        self.assertTrue(reply["reconcile"])
        self.assertEqual(site.deliver(peer, message), reply)
        site.conn.execute("UPDATE ehr_receipts SET outcome=?", ('{"action":"outcome_retired"}',))
        site.conn.commit()
        self.assertEqual(site.deliver(peer, message), {"action": "outcome_retired"})
        ref = fingerprint(identity(visit))
        row = site.conn.execute("SELECT scope,ref,event FROM ehr_withdrawal_review").fetchall()
        self.assertEqual(row, [(peer.scope, ref, message["message_id"])])
        self.assertEqual(site.conn.execute("SELECT withdrawn FROM ehr_fact_history WHERE ref=?", (ref,)).fetchone(), (0,))
        self.assertEqual(site.conn.execute("SELECT count(*) FROM ehr_withdrawal_targets").fetchone(), (1,))

    def test_current_link_is_rechecked_on_first_acceptance(self):
        site = self.site_review(deliver=False)
        msg = self.withdraw(reason="future_code")
        paused = dict(site.link, billing_access="paused")
        with self.assertRaises(Refused):
            site.deliver(self.peer, msg, phase="drain",
                         at_receipt=lambda: site.cfg["links"].update({self.peer.link: paused}))
        for table in ("receipts", "reason_counts", "withdrawal_targets"):
            self.assertEqual(site.conn.execute(f"SELECT count(*) FROM ehr_{table}").fetchone(), (0,))
        site.cfg["links"][self.peer.link] = site.link
        self.assertEqual(site.deliver(self.peer, msg, phase="drain")["count"], 1)

    def test_replaced_admission_checkpoint_blocks_commit_and_replay(self):
        site = self.site_review(deliver=False)
        message = self.withdraw(reason="unassigned_code")

        def replace_config():
            site.h.site.conf["ehr_exchange"] = dict(site.cfg, current_record="changed")

        for expected in (0, 1):
            with self.assertRaisesRegex(Refused, "stale_checkpoint"):
                site.deliver(self.peer, message, phase="drain", at_receipt=replace_config)
            site.h.site.conf["ehr_exchange"] = site.cfg
            for table in ("receipts", "withdrawal_targets", "reason_counts"):
                self.assertEqual(site.conn.execute(f"SELECT count(*) FROM ehr_{table}").fetchone(), (expected,))
            self.assertEqual(site.deliver(self.peer, message, phase="drain")["count"], 1)
        self.assertEqual(site.conn.execute("SELECT total FROM ehr_reason_counts").fetchall(), [(1,)])

    def test_integration_user_change_withholds_an_existing_receipt(self):
        site = self.site_review(deliver=False)
        msg = self.withdraw(reason="future_code")
        first = site.deliver(self.peer, msg, phase="drain")
        self.assertEqual(first["reason"], "withdrawn")
        with self.assertRaises(Refused):
            site.deliver(self.peer, msg, phase="drain",
                         at_receipt=lambda: site.cfg.update(integration_user="new-service"))
        self.assertEqual(site.conn.execute("SELECT total FROM ehr_reason_counts").fetchall(), [(1,)])
        self.assertNotIn("future_code", "\n".join(site.conn.iterdump()))

    def check_legacy_source(self, source):
        from unittest.mock import Mock

        site = self.site_review(self.withdraw(), source=source)
        case = site.h.case
        case.set_onload = Mock()
        case.onload()
        case.set_onload.assert_called_once_with("signed_claim_review", True)
        view = site.review()
        self.assertEqual(view["actions"], ["correct", "void"])
        site.review(work_id=view["id"], action="void")
        self.assertEqual(site.queue()[0]["action"], "void")
        case.charge_source = "Unknown"
        case.set_onload.reset_mock()
        case.onload()
        case.set_onload.assert_not_called()
        with self.assertRaises(PermissionError):
            site.queue()

    def test_legacy_null_chart_source_keeps_review(self):
        self.check_legacy_source(None)

    def test_legacy_empty_chart_source_keeps_review(self):
        self.check_legacy_source("")

    def test_saved_void_still_requires_accepted_receipt_and_target(self):
        site = self.site_review(self.withdraw())
        request = dict(work_id=site.review()["id"], action="void")
        site.review(**request)
        for table in ("receipts", "withdrawal_targets", "withdrawal_choices"):
            with self.subTest(table=table):
                site.conn.execute("SAVEPOINT retained")
                site.conn.execute(f"DELETE FROM ehr_{table}")
                with self.assertRaises(PermissionError):
                    site.queue()
                with self.assertRaises(PermissionError):
                    site.review(**request)
                site.conn.execute("ROLLBACK TO retained")
                self.assertEqual(site.queue()[0]["action"], "void")
        site.conn.execute("DELETE FROM ehr_correction_requests")
        with self.assertRaises(PermissionError):
            site.review()

    def test_changed_valid_reason_or_date_is_refused_before_review(self):
        self.send(self.withdraw())
        self.sql("UPDATE withdrawal_targets SET reason='entered_in_error'")
        with self.assertRaises(RegistryAccessDenied):
            self.work()
        self.sql("UPDATE withdrawal_targets SET reason='withdrawn'")
        self.sql("UPDATE receipts SET accepted='2026-01-01T00:00:00+00:00'")
        with self.assertRaises(RegistryAccessDenied):
            self.work()

    def test_historical_access_requires_a_withdrawal_and_never_reads_the_chart(self):
        from unittest.mock import Mock
        from open_practice.ehr_admission import pair_id

        site = self.site_review(self.withdraw())
        site.h.reader.reset_mock()
        site.h.case.set_onload = Mock()
        site.conn.execute("INSERT INTO ehr_revoked VALUES(?,?)", (pair_id(site.cfg), self.peer.link))
        with self.assertRaises(PermissionError):
            site.review()
        site.link["historical_withdrawals"] = True
        site.h.case.onload()
        site.h.case.set_onload.assert_called_once_with("signed_claim_review", True)
        req = dict(action="void", work_id=site.review()["id"])
        self.assertEqual(site.review(**req), {"status": "recorded"})
        site.conn.execute("DELETE FROM ehr_revoked")
        site.link["billing_access"] = "superseded"
        self.assertEqual(site.queue()[0]["action"], "void")
        site.h.case.set_onload.reset_mock()
        site.h.case.onload()
        site.h.case.set_onload.assert_called_once_with("signed_claim_review", True)
        site.link["billing_access"] = "paused"
        with self.assertRaises(PermissionError):
            site.queue()
        site.h.reader.assert_not_called()

    def test_historical_entitlement_cannot_reveal_or_decide_a_correction(self):
        from unittest.mock import Mock
        from open_practice.ehr_store import SiteLedger

        site = self.site_review()
        req = dict(action="correct", work_id=site.review()["id"])
        site.link.update(historical_withdrawals=True, billing_access="revoked")
        with self.assertRaises(PermissionError):
            site.review(**req)
        self.assertFalse(site.saved())
        site.link["billing_access"] = "active"
        site.review(**req)
        Receiver(self.peer, SiteLedger()).receive(self.peer.pack("notify", self.withdraw()))
        self.assertEqual(site.conn.execute("SELECT count(*) FROM ehr_withdrawal_targets").fetchone(), (1,))
        site.link["billing_access"] = "revoked"
        site.h.case.set_onload = Mock()
        site.h.case.onload()
        site.h.case.set_onload.assert_not_called()
        with self.assertRaises(PermissionError):
            site.review()
        with self.assertRaises(PermissionError):
            site.queue()

    def test_site_withdrawn_fact_can_be_corrected(self):
        site = self.site_review(self.withdraw())
        req = dict(action="correct", work_id=site.review()["id"])
        self.assertEqual(site.review(**req), {"status": "recorded"})
        item, = site.queue()
        self.assertEqual(item["action"], "correct")
        self.assertEqual(item["reason"], "withdrawn")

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
