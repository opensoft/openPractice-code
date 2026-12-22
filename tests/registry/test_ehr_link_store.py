"""Portable link journal tests. site_ehr_link also exercises native MariaDB locks."""

from dataclasses import replace
import json
import os
from pathlib import Path
from secrets import token_bytes
import sqlite3
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase, skipUnless
from unittest.mock import patch
from uuid import uuid4

from open_practice.ehr_contract import EhrRefusal
from open_practice.registry import ehr_staff
from open_practice.registry.context import RegistryAccessDenied
from open_practice.registry.ehr_link import RevisionRejected
from open_practice.registry.ehr_link_store import SiteLinkJournal
from open_practice.registry.transport import ApiFault
from ehr_link_fixture import ChartDouble
from ehr_journal_fixture import Cursor, journal_site


@skipUnless(os.getenv("RATIFIED_PATIENT_LINK_SCHEMA"), "requires the ratified patient-link schema")
class NativeJournalTests(TestCase):
    def setUp(self):
        folder = Path(self.enterContext(TemporaryDirectory()))
        self.trial, self.db, self.key, self.site = self.enterContext(journal_site(folder))
        self.cfg = self.site.conf["ehr_exchange"]
        self.peer = self.trial.chart
        self.route = self.peer.route
        self.journal = self.trial.links
        self.service = self.trial.service()

    def open_site(self):
        self.trial.links = SiteLinkJournal(self.route, key=self.key)
        self.journal = self.trial.links
        self.service = self.trial.service()

    def compare(self, patient="patient-1"):
        ticket = self.service.preview(dict(mode="link_existing", patient_id=patient, ehr_patient_id="OC-1"))
        return dict(comparison=ticket["comparison"], confirmed=True)

    def test_reopen_recovers_the_original_request_and_sealed_receipt(self):
        approval = self.compare()
        exchange = self.peer.exchange

        def lost(request, **options):
            self.assertEqual(SiteLinkJournal(self.route, key=self.key).entry(request["link_id"])["state"], "pending")
            exchange(request, **options)
            raise TimeoutError()

        with patch.object(self.peer, "exchange", lost), self.assertRaises(TimeoutError):
            self.service.confirm(approval)
        self.open_site()
        self.assertIsNone(self.journal.receipt(self.peer.requests[0]["link_id"]))
        confirmed = self.compare()
        result = self.service.confirm(confirmed)
        self.open_site()
        self.assertEqual(self.service.confirm(confirmed), result)
        request, = self.peer.requests
        row = self.journal.entry(result["link_id"])
        self.assertEqual(row["message_id"], request["message_id"])
        self.assertEqual(row["actor"], self.trial.grant.roster_id)
        self.assertEqual(row["target"], request["subject"]["ehr_patient"])
        self.assertNotIn("snapshot", row)
        for field in ("Synthetic-Ana", "1990-04-07", "patient-1", "OC-1", "registrar-1"):
            self.assertNotIn(field, str(self.db.execute("SELECT * FROM ehr_patient_link").fetchall()))

    def test_wrong_site_key_office_and_practice_cannot_read_or_restart(self):
        uid = self.service.confirm(self.compare())["link_id"]
        for route, key in [(self.route, token_bytes(32)), (replace(self.route, practice_id="p2"), self.key),
                           (replace(self.route, office_id="o2"), self.key)]:
            journal = SiteLinkJournal(route, key=key)
            with self.assertRaises(EhrRefusal):
                journal.receipt(uid)
            with self.assertRaises(EhrRefusal):
                journal.latest_attempt(route, "patient-1")
        self.cfg["tenant"] = "other"
        with self.assertRaises(EhrRefusal):
            self.journal.receipt(uid)

    def test_no_approval_no_writes_and_no_dispatch(self):
        with self.assertRaises(ApiFault):
            self.service.confirm(dict(self.compare(), confirmed=False))
        self.assertFalse(self.peer.requests)
        for table in ("ehr_patient_link_guard", "ehr_patient_link"):
            self.assertFalse(self.db.execute(f"SELECT * FROM {table}").fetchall())

    def _lost_rejection(self):
        exchange = self.peer.exchange

        def stale(request, **options):
            self.peer.patients["OC-1"]["revision"] = "rev-new"
            with self.assertRaises(RevisionRejected):
                exchange(request, **options)
            raise TimeoutError()

        with patch.object(self.peer, "exchange", stale), self.assertRaises(TimeoutError):
            self.service.confirm(self.compare())
        self.open_site()
        (request, reply), = self.peer.replies.values()
        self.assertIsNone(reply)
        self.assertEqual(self.journal.entry(request["link_id"])["state"], "pending")
        return request

    def test_recover_lost_revision_rejection_after_restart(self):
        sent = self._lost_rejection()
        link = sent["link_id"]
        original = self.journal.entry(link)
        with patch.object(self.peer, "exchange", side_effect=AssertionError("unexpected resend")):
            with patch.object(self.peer, "read_result", wraps=self.peer.read_result) as lookup:
                self.assertEqual(self._recover(), {"status": "revision_rejected"})
                self.open_site()
                self.assertEqual(self._recover(), {"status": "revision_rejected"})
                lookup.assert_called_once_with("patient-1", link, sent["message_id"])
        closed = self.journal.entry(link)
        self.assertEqual(closed["state"], "revision_rejected")
        for field in ("actor", "message_id", "binding", "confirmed_at"):
            self.assertEqual(closed[field], original[field])
        self.assertFalse(self.peer.requests)
        self.assertFalse(self.peer.links)
        self.assertFalse(self._jobs())
        # Only a new, explicit comparison may issue the replacement request.
        retry = self.compare()
        self.assertFalse(self.peer.links)
        receipt = self.service.confirm(retry)
        self.assertEqual(receipt["status"], "active")
        self.assertNotEqual(receipt["link_id"], link)
        self.assertEqual(list(self.peer.links), [receipt["link_id"]])
        self.assertEqual(self.journal.entry(link), closed)

    def test_recover_revision_requires_exact_proof_and_same_signer(self):
        sent = self._lost_rejection()
        uid, message = sent["link_id"], sent["message_id"]
        before = self.journal.entry(uid)
        for proof in (RevisionRejected(str(uuid4()), message), RevisionRejected(uid, str(uuid4()))):
            with patch.object(self.peer, "read_result", side_effect=proof), self.assertRaises(EhrRefusal):
                self._recover()
        with patch.object(self.peer, "read_result", side_effect=ApiFault(409, "refresh_search")):
            with self.assertRaises(ApiFault):
                self._recover()
        with patch.object(self.peer, "read_result", return_value=None):
            self.assertEqual(self._recover(), {"status": "pending", "link_id": uid})
        with patch.object(self.trial, "grant", replace(self.trial.grant, party_id="other")):
            with patch.object(self.peer, "read_result", side_effect=AssertionError), self.assertRaises(EhrRefusal):
                self._recover()
        self.assertEqual(self.journal.entry(uid), before)
        self.assertFalse(self.peer.links)

    def test_recover_revision_rechecks_patient_office_after_result_read(self):
        sent = self._lost_rejection()
        before = self.journal.entry(sent["link_id"])
        lookup = self.peer.read_result

        def changed(*args):
            self.trial.patients["patient-1"]["office_id"] = "other-office"
            return lookup(*args)

        with patch.object(self.peer, "read_result", changed), self.assertRaises(RegistryAccessDenied):
            self._recover()
        self.assertEqual(self.journal.entry(sent["link_id"]), before)

    def test_recover_revision_cannot_retire_create_new(self):
        view = self.service.preview(dict(mode="create_new", patient_id="patient-1"))
        with patch.object(self.peer, "exchange", side_effect=TimeoutError) as dispatch, self.assertRaises(TimeoutError):
            self.service.confirm(dict(comparison=view["comparison"], confirmed=True))
        request, = dispatch.call_args.args
        self.open_site()
        proof = RevisionRejected(request["link_id"], request["message_id"])
        with patch.object(self.peer, "read_result", side_effect=proof), self.assertRaises(EhrRefusal):
            self._recover()
        self.assertEqual(self._recover(), {"link_id": request["link_id"], "status": "pending"})

    def test_revocation_wins_during_recovery_of_lost_revision_rejection(self):
        sent = self._lost_rejection()
        lookup = self.peer.read_result

        def during_lookup(*args):
            self.revoke(sent["link_id"])
            return lookup(*args)

        with patch.object(self.peer, "read_result", during_lookup):
            self.assertEqual(self._recover(), {"status": "revoked", "link_id": sent["link_id"]})
        self.assertEqual(self.journal.entry(sent["link_id"])["state"], "revoked")
        self.assertFalse(self.peer.links)

    def test_recover_same_rejection_twice_in_flight(self):
        sent = self._lost_rejection()
        lookup = self.peer.read_result
        other = self.service
        self.open_site()
        saved = []

        def during_lookup(*args):
            with patch.object(self.peer, "read_result", lookup):
                self.assertEqual(other.reconcile({"patient_id": "patient-1"}), {"status": "revision_rejected"})
                saved.append(self.journal.entry(sent["link_id"]))
            return lookup(*args)

        with patch.object(self.peer, "read_result", during_lookup):
            self.assertEqual(self._recover(), {"status": "revision_rejected"})
        self.assertEqual(self.journal.entry(sent["link_id"]), saved[0])

    def test_late_rejection_cannot_release_a_replacement_approval(self):
        sent = self._lost_rejection()
        lookup = self.peer.read_result
        other = self.service
        self.open_site()

        def during_lookup(*args):
            with patch.object(self.peer, "read_result", lookup):
                self.assertEqual(other.reconcile({"patient_id": "patient-1"}), {"status": "revision_rejected"})
                retry = self.compare()
                with patch.object(self.peer, "exchange", side_effect=TimeoutError), self.assertRaises(TimeoutError):
                    other.confirm(retry)
            return lookup(*args)

        with patch.object(self.peer, "read_result", during_lookup), self.assertRaises(EhrRefusal):
            self._recover()
        receipt = self._recover()
        self.assertEqual(receipt["status"], "pending")
        self.assertNotEqual(receipt["link_id"], sent["link_id"])
        self.assertFalse(self.peer.links)

    def test_late_rejection_cannot_overwrite_a_saved_success(self):
        ticket = self.compare()
        with patch.object(self.peer, "exchange", side_effect=TimeoutError), self.assertRaises(TimeoutError):
            self.service.confirm(ticket)
        other = self.service
        self.open_site()

        def during_lookup(patient, uid, message):
            self.assertEqual(other.confirm(ticket), {"status": "active", "link_id": uid})
            raise RevisionRejected(uid, message)

        with patch.object(self.peer, "read_result", during_lookup), self.assertRaises(EhrRefusal):
            self._recover()
        self.assertEqual(self._recover()["status"], "active")
        self.assertEqual(len(self.peer.links), 1)

    def test_pre_write_refusal_retires_only_the_rejected_attempt(self):
        def stale(message, **options):
            raise RevisionRejected(message["link_id"], message["message_id"])

        with patch.object(self.peer, "exchange", stale), self.assertRaises(RevisionRejected):
            self.service.confirm(self.compare())
        self.open_site()
        with patch.object(self.peer, "read_result", side_effect=AssertionError("terminal request")):
            for _ in range(2):
                self.assertEqual(self.service.reconcile({"patient_id": "patient-1"}),
                                 {"status": "revision_rejected"})
        self.assertFalse(self.peer.requests)
        self.assertEqual(self.service.confirm(self.compare())["status"], "active")
        rows = self.db.execute("SELECT state FROM ehr_patient_link ORDER BY seq").fetchall()
        self.assertEqual(rows, [("revision_rejected",), ("active",)])

    def test_result_write_rollback_leaves_approval_replayable(self):
        confirm = self.compare()
        finish = self.journal._finish

        def stop(*args):
            finish(*args)
            raise RuntimeError()

        with patch.object(self.journal, "_finish", stop), self.assertRaises(RuntimeError):
            self.service.confirm(confirm)
        self.open_site()
        sent, = self.peer.requests
        self.assertEqual(self.journal.entry(sent["link_id"])["state"], "pending")
        self.assertEqual(self.service.confirm(confirm)["status"], "active")
        self.assertEqual(len(self.peer.requests), 1)

    def test_active_target_conflict_keeps_each_patient_and_one_resolver(self):
        original = self.service.confirm(self.compare())
        self.trial.patients["p2"] = dict(self.trial.patients["patient-1"], patient_id="p2")
        # An independent reply reports success for a target already active here.
        self.service = self.trial.service(ChartDouble(self.route.ehr_issuer, self.trial.schema))
        other = self.service.confirm(self.compare("p2"))
        self.assertEqual(other["status"], "identity_review")
        row = self.journal.entry(other["link_id"])
        self.assertEqual((row["resolver"], row["reason"]), ("openpractice", "second_active_link_same_issuer"))
        self.assertTrue(row["review_id"])
        self.assertEqual(self.journal.receipt(original["link_id"]), original)

    def test_peer_identity_review_is_preserved(self):
        self.peer.patients["OC-1"]["birth_date"] = None
        result = self.service.confirm(self.compare())
        row = self.journal.entry(result["link_id"])
        self.assertEqual((row["state"], row["resolver"]), ("identity_review", "ehr"))
        self.assertEqual(row["review_id"], next(iter(self.peer.replies.values()))[1]["payload"]["review_id"])

    def test_revocation_wins_over_cached_success(self):
        confirm = self.compare()
        uid = self.service.confirm(confirm)["link_id"]
        self.db.execute("INSERT INTO ehr_revoked VALUES (?,?,?)", (self.journal.channel, uid, 1))
        self.db.commit()
        self.assertEqual(self.service.confirm(confirm), {"link_id": uid, "status": "revoked"})
        self.assertEqual(len(self.peer.requests), 1)

    def test_tampered_receipt_cannot_authorize_a_retry(self):
        result = self.service.confirm(self.compare())
        self.db.execute("UPDATE ehr_patient_link SET request_id=?", (str(uuid4()),))
        self.db.commit()
        with self.assertRaises(EhrRefusal):
            self.journal.receipt(result["link_id"])

    def test_reused_reply_id_cannot_resolve_another_request(self):
        first = self.service.confirm(self.compare())
        used = self.journal.entry(first["link_id"])["result_id"]
        exchange = self.peer.exchange

        def replay(*args, **options):
            return dict(exchange(*args, **options), message_id=used.upper())

        with patch.object(self.peer, "exchange", replay), self.assertRaises(EhrRefusal):
            self.service.confirm(self.compare())
        self.assertEqual(self.journal.receipt(first["link_id"]), first)
        self.assertIsNone(self.journal.receipt(self.peer.requests[-1]["link_id"]))

    def revoke(self, uid):
        self.db.execute("INSERT INTO ehr_revoked VALUES (?,?,?)", (self.journal.channel, uid, 1))
        self.db.commit()

    def test_fresh_journal_in_another_tenant_cannot_recover_the_old_receipt(self):
        uid = self.service.confirm(self.compare())["link_id"]
        self.revoke(uid)
        self.cfg["tenant"] = "another"
        self.open_site()
        with self.assertRaises(EhrRefusal):
            self.journal.receipt(uid)
        with self.assertRaises(EhrRefusal):
            self.journal.entry(uid)

    def test_revoked_pending_approval_cannot_dispatch_again(self):
        confirmation = self.compare()
        with patch.object(self.peer, "exchange", side_effect=TimeoutError()), self.assertRaises(TimeoutError):
            self.service.confirm(confirmation)
        uid = self.journal.latest_attempt(self.route, "patient-1")["link_id"]
        self.revoke(uid)
        with patch.object(self.peer, "exchange") as exchange:
            self.assertEqual(self.service.confirm(confirmation), dict(link_id=uid, status="revoked"))
            exchange.assert_not_called()

    def test_relink_after_revocation_keeps_prior_evidence(self):
        uid = self.service.confirm(self.compare())["link_id"]
        self.revoke(uid)
        self.service = self.trial.service(ChartDouble(self.route.ehr_issuer, self.trial.schema))
        replacement = self.service.confirm(self.compare())
        self.assertEqual(replacement["status"], "active")
        self.assertNotEqual(replacement["link_id"], uid)
        self.assertEqual(self.journal.receipt(uid)["status"], "revoked")
        self.assertEqual(self.journal.entry(uid)["actor"], self.trial.grant.roster_id)

    def test_partial_restore_cannot_issue_a_second_request(self):
        confirmation = self.compare()
        with patch.object(self.peer, "exchange", side_effect=TimeoutError()), self.assertRaises(TimeoutError):
            self.service.confirm(confirmation)
        self.db.execute("DELETE FROM ehr_patient_link_guard")
        self.db.commit()
        self.key = token_bytes(32)
        self.open_site()
        with self.assertRaises(EhrRefusal):
            self.compare()
        with self.assertRaises(EhrRefusal):
            self.service.confirm(confirmation)
        self.assertFalse(self.peer.requests)

    def test_reply_must_use_a_distinct_uuid(self):
        exchange = self.peer.exchange

        def reflected(message, **options):
            return dict(exchange(message, **options), message_id=message["message_id"].upper())

        with patch.object(self.peer, "exchange", reflected), self.assertRaises(EhrRefusal):
            self.service.confirm(self.compare())
        self.assertTrue(self.journal.latest_attempt(self.route, "patient-1")["pending"])

    def test_remote_read_failure_takes_no_extra_database_connection(self):
        approval = self.compare()
        with patch.object(self.site.db, "get_connection") as connect:
            with patch.object(self.peer, "demographics", side_effect=TimeoutError()), self.assertRaises(TimeoutError):
                self.service.confirm(approval)
            connect.assert_not_called()

    def test_incomplete_active_slots_and_altered_result_index_are_rejected(self):
        uid = self.service.confirm(self.compare())["link_id"]
        with self.assertRaises(sqlite3.IntegrityError):
            self.db.execute("UPDATE ehr_patient_link SET active_target=NULL")
        self.db.rollback()
        self.db.execute("UPDATE ehr_patient_link SET result_key=?", ("0" * 64,))
        self.db.commit()
        with self.assertRaises(EhrRefusal):
            self.journal.receipt(uid)

    def _lost_reply(self):
        exchange = self.peer.exchange

        def lost(*args, **kwargs):
            exchange(*args, **kwargs)
            raise TimeoutError()

        with patch.object(self.peer, "exchange", lost), self.assertRaises(TimeoutError):
            self.service.confirm(self.compare())
        self.open_site()
        self.enterContext(patch.object(self.peer, "exchange", side_effect=AssertionError("unexpected dispatch")))
        sent, = self.peer.requests
        return sent

    def _recover(self):
        return self.service.reconcile({"patient_id": "patient-1"})

    def test_recover_exact_original_result_while_only_sending_identifiers(self):
        sent = self._lost_reply()
        read = self.peer.read_result
        with patch.object(self.peer, "read_result", wraps=read) as replay:
            receipt = self._recover()
            self.assertEqual(receipt, dict(link_id=sent["link_id"], status="active"))
            self.open_site()
            self.assertEqual(self._recover(), receipt)
            replay.assert_called_once_with("patient-1", sent["link_id"], sent["message_id"])
        row = self.journal.entry(receipt["link_id"])
        self.assertEqual(row["subject"], sent["subject"])
        self.assertEqual(row["result_id"], self.peer.replies[sent["message_id"]][1]["message_id"])
        self.assertNotIn("snapshot", row)
        self.assertNotIn("OC-1", str(self.db.execute("SELECT * FROM ehr_patient_link").fetchall()))

    def _held(self, sent):
        receipt = self._recover()
        self.assertEqual(receipt, dict(link_id=sent["link_id"], status="comparison_required"))
        self.open_site()
        with patch.object(self.peer, "read_result", side_effect=AssertionError):
            self.assertEqual(self._recover(), receipt)
        row = self.journal.entry(sent["link_id"])
        self.assertEqual(row["message_id"], sent["message_id"])
        self.assertEqual(row["peer_result"], "linked")
        self.assertEqual(row["actor"], self.trial.grant.roster_id)
        self.assertEqual(row["target"], sent["subject"]["ehr_patient"])
        self.assertEqual(row["version"], 1)
        slots = self.db.execute("SELECT active_patient,active_target FROM ehr_patient_link").fetchall()
        self.assertEqual(slots, [(None, None)])
        with self.assertRaisesRegex(ApiFault, "action_held"):
            self.compare()
        with self.assertRaisesRegex(ApiFault, "action_held"):
            self.service.preview(dict(patient_id="patient-1", mode="create_new"))

    def test_edited_patient_keeps_original_approval_and_result_on_hold(self):
        sent = self._lost_reply()
        self.trial.patients["patient-1"].update(preferred_name="Synthetic-Edit", revision="revision-b")
        self.trial.version += 1
        self._held(sent)

    def test_chart_revision_change_holds_even_if_display_fields_match(self):
        sent = self._lost_reply()
        self.peer.patients["OC-1"]["revision"] = "rev-2"
        self._held(sent)

    def test_missing_or_unavailable_replay_keeps_approval_pending(self):
        sent = self._lost_reply()
        uid = sent["link_id"]
        with patch.object(self.peer, "read_result", return_value=None):
            self.assertEqual(self._recover(), dict(link_id=uid, status="pending"))
        with patch.object(self.peer, "read_result", side_effect=TimeoutError), self.assertRaises(TimeoutError):
            self._recover()
        with patch.object(self.peer, "read_result", None), self.assertRaises(EhrRefusal):
            self._recover()
        self.assertIsNone(self.journal.receipt(uid))
        self.assertEqual(self._recover()["status"], "active")

    def test_recovery_cannot_retarget_or_accept_a_different_request_or_version(self):
        sent = self._lost_reply()
        reply = self.peer.replies[sent["message_id"]][1]
        sub = reply["subject"]
        for changes in (
            dict(issuer="wrong-issuer"), dict(link_id=str(uuid4())), dict(correlation_id=str(uuid4())),
            dict(message_id=sent["message_id"]), dict(payload=dict(result="linked", applied_version=2)),
            dict(subject=dict(sub, ehr_patient=dict(sub["ehr_patient"], value="OC-OTHER"))),
            dict(subject=dict(sub, openpractice_patient=dict(sub["openpractice_patient"], value="other"))),
        ):
            with self.subTest(changed=list(changes)), patch.object(self.peer, "read_result", return_value=dict(reply, **changes)):
                with self.assertRaises(EhrRefusal):
                    self._recover()
                self.assertIsNone(self.journal.receipt(sent["link_id"]))
        self.assertEqual(self._recover()["status"], "active")

    def test_no_request_after_expiry_requires_current_patient_access_and_empty_journal(self):
        from open_practice.registry.context import RegistryAccessDenied

        unsent = self.compare()
        with patch("cryptography.fernet.time.time", return_value=4102444800), self.assertRaises(ApiFault):
            self.service.confirm(unsent)
        with patch.object(self.peer, "read_result", side_effect=AssertionError):
            with patch.dict(self.trial.patients["patient-1"], active=False), self.assertRaises(RegistryAccessDenied):
                self._recover()
            self.assertEqual(self._recover(), {"status": "no_request"})
        self.assertFalse(self.peer.requests)
        self.assertFalse(self.db.execute("SELECT 1 FROM ehr_patient_link").fetchall())
        self.assertEqual(self.service.confirm(self.compare())["status"], "active")
        self.assertEqual(len(self.peer.requests), 1)

    def test_confirm_can_finish_before_empty_journal_read_without_inverting_locks(self):
        from concurrent.futures import ThreadPoolExecutor

        signed = self.compare()
        with patch.object(self.trial, "links", SiteLinkJournal(self.route, key=self.key)):
            other = self.trial.service()
        verify = self.service._verify_retry
        with ThreadPoolExecutor(max_workers=1) as workers:
            def concurrent_confirm(actor, patient_id):
                # Site confirmation takes the patient lock before the journal.
                # A status reader waiting on that patient must not hold the journal.
                self.assertFalse(self.journal.locked)
                self.assertIsNone(self.journal._connection)
                receipt = workers.submit(other.confirm, signed).result(timeout=10)
                self.assertEqual(receipt["status"], "active")
                verify(actor, patient_id)

            with patch.object(self.service, "_verify_retry", concurrent_confirm):
                result = self._recover()
        self.assertEqual(result, {"link_id": self.peer.requests[0]["link_id"], "status": "active"})
        self.assertEqual(len(self.peer.requests), 1)

    def test_pending_comparison_reuses_only_the_signed_request(self):
        original = self.compare()
        with patch.object(self.peer, "exchange", side_effect=TimeoutError) as offline, self.assertRaises(TimeoutError):
            self.service.confirm(original)
        request, = offline.call_args.args
        with patch("cryptography.fernet.time.time", return_value=4102444800), self.assertRaises(ApiFault):
            self.service.confirm(original)
        self.open_site()
        saved = dict(patient_id="patient-1", link_id=request["link_id"])
        with patch.object(self.peer, "demographics", side_effect=AssertionError):
            with self.assertRaises(ApiFault):
                self.service.compare_pending(dict(saved, ehr_patient_id="OC-2"))
            with self.assertRaises(ApiFault):
                self.service.compare_pending(dict(saved, link_id=str(uuid4())))
            with patch.object(self.trial, "grant", replace(self.trial.grant, party_id="other")):
                with self.assertRaises(EhrRefusal):
                    self.service.compare_pending(saved)
        with patch.dict(self.peer.patients["OC-1"], revision="changed"):
            with self.assertRaises(EhrRefusal):
                self.service.compare_pending(saved)
        with patch.dict(self.trial.patients["patient-1"], revision="changed"):
            with self.assertRaises(EhrRefusal):
                self.service.compare_pending(saved)
        self.assertFalse(self.peer.requests)
        view = self.service.compare_pending(saved)
        self.assertEqual(view["mode"], "link_existing")
        self.assertEqual(view["practice"], view["ehr"])
        self.assertNotEqual(view["comparison"], original["comparison"])
        with self.assertRaises(ApiFault):
            self.service.confirm(dict(comparison=view["comparison"], confirmed=False))
        self.assertFalse(self.peer.requests)
        self.service.confirm(dict(comparison=view["comparison"], confirmed=True))
        self.assertEqual(self.peer.requests, [request])
        with self.assertRaises(ApiFault):
            self.service.compare_pending(saved)

    def test_pending_comparison_stops_if_a_receipt_arrives_during_read(self):
        request = self._lost_reply()
        saved = dict(patient_id="patient-1", link_id=request["link_id"])
        read = self.peer.demographics

        def resolve(*args):
            with patch.object(self.peer, "demographics", read):
                self.assertEqual(self._recover()["status"], "active")
            return read(*args)

        with patch.object(self.peer, "demographics", resolve), self.assertRaises(ApiFault):
            self.service.compare_pending(saved)
        self.assertEqual(len(self.peer.requests), 1)
        self.assertEqual(self.journal.receipt(request["link_id"])["status"], "active")

    def test_lookup_is_restricted_to_the_approved_signer_and_server_selection(self):
        self._lost_reply()
        with patch.object(self.peer, "read_result", side_effect=AssertionError):
            for field in ("subject", "ehr_patient_id", "link_id", "reply", "issuer", "actor"):
                with self.assertRaises(ApiFault):
                    self.service.reconcile({"patient_id": "patient-1", field: "arbitrary"})
            self.trial.grant = replace(self.trial.grant, party_id="different-signer")
            with self.assertRaises(EhrRefusal):
                self._recover()

    def test_legacy_approval_without_selected_subject_fails_closed(self):
        sent = self._lost_reply()
        row = self.journal.entry(sent["link_id"])
        row.pop("subject")
        self.db.execute("UPDATE ehr_patient_link SET evidence=?", (self.journal._seal(row),))
        self.db.commit()
        with patch.object(self.peer, "read_result", side_effect=AssertionError), self.assertRaises(EhrRefusal):
            self._recover()
        self.assertIsNone(self.journal.receipt(sent["link_id"]))

    def test_revocation_during_lookup_wins_even_if_original_result_succeeded(self):
        sent = self._lost_reply()
        read = self.peer.read_result

        def revoke(*args):
            self.db.execute("INSERT INTO ehr_revoked VALUES (?,?,?)", (self.journal.channel, sent["link_id"], 1))
            self.db.commit()
            return read(*args)

        with patch.object(self.peer, "read_result", revoke), patch.object(self.peer, "demographics", side_effect=AssertionError):
            self.assertEqual(self._recover()["status"], "revoked")
        self.assertNotIn("result_id", self.journal.entry(sent["link_id"]))

    def test_peer_review_keeps_its_original_resolver_and_cannot_be_replaced(self):
        self.peer.patients["OC-1"]["birth_date"] = None
        sent = self._lost_reply()
        self.assertEqual(self._recover()["status"], "identity_review")
        row = self.journal.entry(sent["link_id"])
        self.assertEqual(row["resolver"], "ehr")
        self.assertEqual(row["review_id"], self.peer.replies[sent["message_id"]][1]["payload"]["review_id"])
        with self.assertRaisesRegex(ApiFault, "action_held"):
            self.compare()

    def test_correlated_refusal_allows_a_new_comparison(self):
        sent = self._lost_reply()
        reply = self.peer.replies[sent["message_id"]][1]
        refused = dict(reply, payload=dict(result="refused", refuse_reason="schema_invalid"))
        with patch.object(self.peer, "read_result", return_value=refused):
            self.assertEqual(self._recover()["status"], "refused")
        self.assertTrue(self.compare()["comparison"])
        self.assertEqual(len(self.peer.requests), 1)

    def test_recovery_rolls_back_and_reopens_with_the_same_approval(self):
        sent = self._lost_reply()
        finish = self.journal._finish

        def stop(*args):
            finish(*args)
            raise RuntimeError()

        with patch.object(self.journal, "_finish", stop), self.assertRaises(RuntimeError):
            self._recover()
        self.open_site()
        self.assertIsNone(self.journal.receipt(sent["link_id"]))
        self.assertEqual(self._recover()["status"], "active")

    def test_unresolved_peer_link_reserves_the_target_until_revoked(self):
        sent = self._lost_reply()
        self.peer.patients["OC-1"]["revision"] = "rev-2"
        self._held(sent)
        self.trial.patients["p2"] = dict(self.trial.patients["patient-1"], patient_id="p2")
        self.service = self.trial.service(ChartDouble(self.route.ehr_issuer, self.trial.schema))
        other = self.service.confirm(self.compare("p2"))
        self.assertEqual(other["status"], "identity_review")
        row = self.journal.entry(other["link_id"])
        self.assertEqual((row["resolver"], row["reason"]), ("openpractice", "second_active_link_same_issuer"))
        self.db.execute("INSERT INTO ehr_revoked VALUES (?,?,?)", (self.journal.channel, sent["link_id"], 1))
        self.db.commit()
        self.trial.patients["p3"] = dict(self.trial.patients["patient-1"], patient_id="p3")
        self.service = self.trial.service(ChartDouble(self.route.ehr_issuer, self.trial.schema))
        self.assertEqual(self.service.confirm(self.compare("p3"))["status"], "active")
        self.assertEqual(self.journal.receipt(sent["link_id"])["status"], "revoked")

    def test_inactive_or_moved_patient_is_denied_before_looking_up_a_result(self):
        self._lost_reply()
        with patch.object(self.peer, "read_result", side_effect=AssertionError):
            for change in (dict(active=False), dict(office_id="elsewhere")):
                with patch.dict(self.trial.patients["patient-1"], change), self.assertRaises(PermissionError):
                    self._recover()

    def test_change_during_chart_read_keeps_approval_pending(self):
        sent = self._lost_reply()
        read = self.peer.demographics

        def change(*args):
            self.trial.version += 1
            return read(*args)

        with patch.object(self.peer, "demographics", change), self.assertRaisesRegex(ApiFault, "refresh_search"):
            self._recover()
        self.assertIsNone(self.journal.receipt(sent["link_id"]))
        self._held(sent)

    def test_cached_reply_is_frozen_before_subsequent_peer_calls(self):
        sent = self._lost_reply()
        cached = self.peer.replies[sent["message_id"]][1]
        read = self.peer.demographics

        def change(*args):
            cached["subject"]["ehr_patient"]["value"] = "OC-OTHER"
            return read(*args)

        with patch.object(self.peer, "read_result", return_value=cached), patch.object(self.peer, "demographics", change):
            self.assertEqual(self._recover()["status"], "active")
        self.assertEqual(self.journal.entry(sent["link_id"])["target"], sent["subject"]["ehr_patient"])

    def _competing_confirmation(self, *, disagree=False):
        ticket = self.compare()
        lookup = self.peer.read_result
        with patch.object(self.peer, "exchange", side_effect=TimeoutError), self.assertRaises(TimeoutError):
            self.service.confirm(ticket)
        signer = self.service
        self.open_site()

        def raced(*args):
            signer.confirm(ticket)
            result = lookup(*args)
            return dict(result, payload=dict(result="refused", refuse_reason="schema_invalid")) if disagree else result

        with patch.object(self.peer, "read_result", raced):
            return self._recover()

    def test_matching_concurrent_confirmation_cannot_unblock_a_review(self):
        self.peer.patients["OC-1"]["birth_date"] = None
        self.assertEqual(self._competing_confirmation()["status"], "identity_review")
        with self.assertRaisesRegex(ApiFault, "action_held"):
            self.compare()
        self.assertEqual(len(self.peer.requests), 1)

    def test_divergent_recovery_is_rejected_after_confirmation_wins(self):
        with self.assertRaises(EhrRefusal):
            self._competing_confirmation(disagree=True)
        self.assertEqual(self._recover()["status"], "active")

    def test_divergent_confirmation_is_rejected_after_recovery_wins(self):
        ticket = self.compare()
        signer = self.service
        self.open_site()
        exchange = self.peer.exchange

        def raced(*args, **kwargs):
            result = exchange(*args, **kwargs)
            self.assertEqual(self._recover()["status"], "active")
            return dict(result, payload=dict(result="refused", refuse_reason="schema_invalid"))

        with patch.object(self.peer, "exchange", raced), self.assertRaises(EhrRefusal):
            signer.confirm(ticket)
        self.assertEqual(self._recover()["status"], "active")

    def test_chart_change_during_last_admission_blocks_activation(self):
        sent = self._lost_reply()
        access = self.peer.access
        calls = []

        def change(patient):
            calls.append(patient)
            if len(calls) == 3:
                self.peer.patients["OC-1"]["revision"] = "rev-2"
            return access(patient)

        with patch.object(self.peer, "access", change):
            self.assertEqual(self._recover(), dict(link_id=sent["link_id"], status="comparison_required"))
        self.assertEqual(len(calls), 3)

    def test_loss_of_grant_during_admission_prevents_further_reads(self):
        sent = self._lost_reply()
        access = self.peer.access

        def revoke(patient):
            self.trial.grant = replace(self.trial.grant, active=False)
            return access(patient)

        with patch.object(self.peer, "access", revoke), patch.object(self.peer, "read_result", side_effect=AssertionError):
            with self.assertRaises(PermissionError):
                self._recover()
        self.assertIsNone(self.journal.receipt(sent["link_id"]))

    def test_partial_restore_of_held_target_cannot_allow_a_second_claim(self):
        sent = self._lost_reply()
        self.peer.patients["OC-1"]["revision"] = "rev-2"
        self._held(sent)
        self.db.execute("DELETE FROM ehr_patient_link_hold")
        self.db.commit()
        self.open_site()
        self.trial.patients["p2"] = dict(self.trial.patients["patient-1"], patient_id="p2")
        independent = ChartDouble(self.route.ehr_issuer, self.trial.schema)
        self.service = self.trial.service(independent)
        with self.assertRaises(EhrRefusal):
            self.service.confirm(self.compare("p2"))
        self.assertEqual(independent.requests, [])
        self.assertEqual(self.journal.receipt(sent["link_id"])["status"], "comparison_required")

    def _hold_for_comparison(self, *, chart_only=False):
        sent = self._lost_reply()
        if chart_only:
            self.peer.patients["OC-1"].update(revision="rev-2")
        else:
            self.trial.patients["patient-1"].update(preferred_name="Synthetic-Preferred", revision="rev-2")
            self.trial.version += 1
        self._held(sent)
        self.enterContext(patch.object(self.peer, "read_result", side_effect=AssertionError("unexpected replay")))
        return self.journal.entry(sent["link_id"])

    def _recheck(self):
        return self.service.compare_recovered({"patient_id": "patient-1"})

    def _sign(self, view):
        return self.service.confirm_recovered(dict(comparison=view["comparison"], confirmed=True))

    def _jobs(self):
        return self.db.execute("SELECT message_id,link_id,ordinal,sealed FROM ehr_patient_link_outbox").fetchall()

    def _still_held(self, row):
        self.assertEqual(self.journal.entry(row["link_id"]), row)
        self.assertEqual(self.db.execute("SELECT link_id FROM ehr_patient_link_hold").fetchall(), [(row["link_id"],)])
        self.assertEqual(self._jobs(), [])

    def test_comparison_requires_explicit_signer_decision_and_no_target_input(self):
        row = self._hold_for_comparison()
        view = self._recheck()
        self.assertEqual(view["mode"], "comparison_required")
        self.assertEqual(view["practice"], view["ehr"])
        self.assertEqual(set(view["practice"]), {"name", "birth_date", "administrative_sex"})
        self.assertNotIn("Synthetic", view["comparison"])
        for flag in (False, None, 1, "true"):
            with self.assertRaises(ApiFault):
                self.service.confirm_recovered(dict(comparison=view["comparison"], confirmed=flag))
        with self.assertRaises(ApiFault):
            self.service.confirm(dict(comparison=view["comparison"], confirmed=True))
        for key in ("ehr_patient_id", "link_id", "actor", "patient_id_override", "snapshot"):
            with self.assertRaises(ApiFault):
                self.service.compare_recovered({"patient_id": "patient-1", key: "other"})
            with self.assertRaises(ApiFault):
                self.service.confirm_recovered({"comparison": view["comparison"], "confirmed": True, key: "other"})
        self._still_held(row)

    def test_recheck_retains_original_and_queues_only_current_version_once(self):
        row = self._hold_for_comparison()
        first, other = self._recheck(), self._recheck()
        receipt = self._sign(first)
        self.assertEqual(receipt, dict(link_id=row["link_id"], status="active"))
        self.open_site()
        self.assertEqual(self._sign(first), receipt)
        with self.assertRaises(EhrRefusal):
            self._sign(other)
        fresh = self.journal.entry(row["link_id"])
        for field, value in row.items():
            if field != "state":
                self.assertEqual(fresh[field], value, field)
        decision = fresh["recheck"]
        self.assertEqual(decision["version"], 2)
        self.assertEqual(decision["actor"], self.trial.grant.roster_id)
        self.assertNotEqual(decision["comparison"], row["comparison"])
        self.assertTrue(decision["confirmed_at"])
        self.assertFalse(self.db.execute("SELECT 1 FROM ehr_patient_link_hold").fetchone())
        job, = self._jobs()
        self.assertEqual(job[:3], (decision["update_id"], row["link_id"], 2))
        self.assertNotIn("Synthetic", job[3])
        self.assertNotIn("Synthetic", str(self.db.execute("SELECT * FROM ehr_patient_link").fetchall()))
        message = json.loads(self.journal.cipher.decrypt(job[3].encode()))
        self.assertEqual(message["message_id"], decision["update_id"])
        self.assertEqual(message["subject"], row["subject"])
        self.assertEqual(message["message_type"], "demographics.updated")
        body = message["payload"]
        self.assertEqual(body["demographic_version"], 2)
        self.assertEqual(body["changed_fields"], ["preferred_name"])
        self.assertEqual(body["provenance"]["reason"], "republish_after_review")
        self.assertEqual(body["snapshot"]["preferred_name"], "Synthetic-Preferred")
        self.assertFalse({"guarantor", "coverages", "notes"} & body["snapshot"].keys())
        self.assertEqual(len(self.peer.requests), 1)

    def test_chart_only_recheck_activates_without_a_duplicate_snapshot(self):
        row = self._hold_for_comparison(chart_only=True)
        self.assertEqual(self._sign(self._recheck())["status"], "active")
        self.assertIsNone(self.journal.entry(row["link_id"])["recheck"]["update_id"])
        self.assertFalse(self._jobs())

    def test_recheck_rejects_edits_on_either_side_and_uses_fresh_data(self):
        row = self._hold_for_comparison()
        view = self._recheck()
        self.peer.patients["OC-1"]["revision"] = "rev-3"
        with self.assertRaisesRegex(ApiFault, "refresh_search"):
            self._sign(view)
        view = self._recheck()
        self.trial.patients["patient-1"].update(revision="rev-4", preferred_name="Synthetic-Latest")
        self.trial.version += 1
        with self.assertRaisesRegex(ApiFault, "refresh_search"):
            self._sign(view)
        self._still_held(row)
        self.assertEqual(self._sign(self._recheck())["status"], "active")
        job, = self._jobs()
        self.assertEqual(job[2], 3)
        message = json.loads(self.journal.cipher.decrypt(job[3].encode()))
        self.assertEqual(message["payload"]["snapshot"]["preferred_name"], "Synthetic-Latest")

    def test_recheck_requires_current_reciprocal_link_and_exact_target(self):
        row = self._hold_for_comparison()
        view = self._recheck()
        with patch.dict(self.peer.links, clear=True), self.assertRaises(EhrRefusal):
            self._sign(view)
        with patch.object(self.peer, "linked_demographics", None), self.assertRaises(EhrRefusal):
            self._sign(view)
        for field, value in (("id", "other"), ("namespace", "other"), ("issuer", "elsewhere")):
            with patch.dict(self.peer.patients["OC-1"], {field: value}), self.assertRaises(EhrRefusal):
                self._recheck()
        self._still_held(row)

    def test_recheck_token_expires_and_is_scoped_to_the_original_signer(self):
        row = self._hold_for_comparison()
        view = self._recheck()
        with patch("cryptography.fernet.time.time", return_value=4102444800), self.assertRaises(ApiFault):
            self._sign(view)
        with self.assertRaises(ApiFault):
            self._sign(dict(view, comparison=view["comparison"][1:]))
        self.trial.grant = replace(self.trial.grant, party_id="different-human")
        with self.assertRaises(ApiFault):
            self._sign(view)
        with self.assertRaises(EhrRefusal):
            self._recheck()
        self._still_held(row)

    def test_recheck_revocation_during_final_peer_read_wins(self):
        row = self._hold_for_comparison()
        view = self._recheck()
        read = self.peer.linked_demographics

        def revoke(*args):
            self.db.execute("INSERT INTO ehr_revoked VALUES (?,?,?)", (self.journal.channel, row["link_id"], 1))
            self.db.commit()
            return read(*args)

        with patch.object(self.peer, "linked_demographics", revoke), self.assertRaises(EhrRefusal):
            self._sign(view)
        self.assertEqual(self.journal.receipt(row["link_id"])["status"], "revoked")
        self.assertFalse(self._jobs())

    def test_recheck_identity_review_never_enters_local_confirmation(self):
        self.peer.patients["OC-1"]["birth_date"] = None
        self._lost_reply()
        self.assertEqual(self._recover()["status"], "identity_review")
        with patch.object(self.peer, "linked_demographics", side_effect=AssertionError), self.assertRaises(EhrRefusal):
            self._recheck()

    def test_recheck_cannot_claim_success_if_approval_fields_are_missing(self):
        row = self._hold_for_comparison()
        row.pop("field_keys")
        self.db.execute("UPDATE ehr_patient_link SET evidence=?", (self.journal._seal(row),))
        self.db.commit()
        with self.assertRaises(EhrRefusal):
            self._sign(self._recheck())
        self._still_held(row)

    def test_recheck_cannot_bypass_missing_target_reservation(self):
        row = self._hold_for_comparison()
        view = self._recheck()
        self.db.execute("DELETE FROM ehr_patient_link_hold")
        self.db.commit()
        with patch.object(self.peer, "linked_demographics", side_effect=AssertionError), self.assertRaises(EhrRefusal):
            self._sign(view)
        self.assertEqual(self.journal.entry(row["link_id"]), row)
        self.assertFalse(self._jobs())

    def test_recheck_rollback_after_enqueuing_preserves_the_reservation(self):
        row = self._hold_for_comparison()
        view = self._recheck()
        queue = self.journal._queue_republication

        def interrupt(*args):
            self.assertTrue(queue(*args))
            raise RuntimeError()

        with patch.object(self.journal, "_queue_republication", interrupt), self.assertRaises(RuntimeError):
            self._sign(view)
        self.open_site()
        self._still_held(row)
        self.assertEqual(self._sign(view)["status"], "active")
        self.assertEqual(len(self._jobs()), 1)

    def test_committed_recheck_retry_returns_original_receipt_after_an_edit(self):
        held = self._hold_for_comparison()
        view = self._recheck()
        receipt = self._sign(view)
        original = self.journal.entry(held["link_id"])
        jobs = self._jobs()
        self.open_site()
        self.peer.patients["OC-1"]["revision"] = "later-chart"
        self.trial.patients["patient-1"].update(preferred_name="Synthetic-Later", revision="rev-4")
        self.trial.version += 1
        with (patch.object(self.peer, "linked_demographics", side_effect=AssertionError),
              patch.object(self.service, "_projection", side_effect=AssertionError)):
            self.assertEqual(self._sign(view), receipt)
            self.trial.grant = replace(self.trial.grant, active=False)
            with self.assertRaises(PermissionError):
                self._sign(view)
        self.assertEqual(self.journal.entry(held["link_id"]), original)
        self.assertEqual(self._jobs(), jobs)

    def test_recheck_revalidates_peer_admission_after_lookup(self):
        row = self._hold_for_comparison()
        view = self._recheck()
        lookup = self.peer.linked_demographics

        def change_route(*args):
            chart = lookup(*args)
            self.peer.route = replace(self.route, office_id="elsewhere")
            return chart

        with patch.object(self.peer, "linked_demographics", change_route), self.assertRaises(EhrRefusal):
            self._sign(view)
        self._still_held(row)

    def test_recheck_rejects_non_scalar_display_fields(self):
        row = self._hold_for_comparison()
        for field in ("name", "birth_date", "administrative_sex", "revision"):
            with patch.dict(self.peer.patients["OC-1"], {field: {"extra": "private"}}), self.assertRaises(EhrRefusal):
                self._recheck()
        self._still_held(row)

    def test_recheck_does_not_authorize_an_empty_or_different_dob(self):
        row = self._hold_for_comparison()
        for dob in (None, "1990-04-08"):
            with patch.dict(self.peer.patients["OC-1"], birth_date=dob):
                view = self._recheck()
                self.assertEqual(view["ehr"]["birth_date"], dob)
                with self.assertRaisesRegex(ApiFault, "action_held"):
                    self._sign(view)
        self._still_held(row)

    def test_terminal_receipt_rolls_back_activation_and_encrypted_job(self):
        row = self._hold_for_comparison()
        view = self._recheck()
        revoked = dict(link_id=row["link_id"], status="revoked")
        with patch.object(self.journal, "receipt", return_value=revoked), self.assertRaises(EhrRefusal):
            self._sign(view)
        self.open_site()
        self._still_held(row)

    def test_recheck_removed_field_is_listed_without_copying_its_previous_value(self):
        self.trial.patients["patient-1"]["preferred_name"] = "Synthetic-Former"
        sent = self._lost_reply()
        self.trial.patients["patient-1"].pop("preferred_name")
        self.trial.version += 1
        self._held(sent)
        row = self.journal.entry(sent["link_id"])
        for key in ("birth_date", "preferred_name", "Synthetic-Former", "1990-04-07"):
            self.assertNotIn(key, str(row))
        self._sign(self._recheck())
        job, = self._jobs()
        msg = json.loads(self.journal.cipher.decrypt(job[3].encode()))
        self.assertEqual(msg["payload"]["changed_fields"], ["preferred_name"])
        self.assertNotIn("preferred_name", msg["payload"]["snapshot"])
        self.assertNotIn("Synthetic-Former", str(msg))

    def _pending_update(self):
        from ehr_publication_fixture import PublicationChart

        self.peer = self.trial.chart = PublicationChart(self.route.ehr_issuer, self.trial.schema)
        self.open_site()
        uid = self._hold_for_comparison()["link_id"]
        self._sign(self._recheck())
        return uid, self._jobs()[0][0]

    def _worker(self, *, limit=3, route=None):
        from open_practice.registry.ehr_delivery import SiteDelivery

        return SiteDelivery(route=route or self.route, key=self.key, peer=self.peer,
                            owner_roster="registrar-1", max_attempts=limit)

    def _job_state(self, key):
        return self.db.execute("SELECT state,attempts,owner FROM ehr_patient_link_outbox WHERE message_id=?",
                               (key,)).fetchone()

    def _revoke_delivery(self, uid):
        self.db.execute("INSERT INTO ehr_revoked VALUES (?,?,?)", (self.journal.channel, uid, 1))
        self.db.commit()

    def _corrections(self, *, route=None):
        from open_practice.registry.ehr_corrections import Corrections, CorrectionRoute
        from open_practice.registry.ehr_correction_site import _Publisher

        policy = CorrectionRoute("registrar-1", "synthetic-cover", "synthetic-controller", due_seconds=60)
        return Corrections(_Publisher(route or self.route, policy, peer=self.peer), route=policy,
                           now=lambda: self.now)

    def _proposal(self):
        from ehr_correction_fixture import CorrectionChart
        from ehr_link_fixture import synthetic_legal_name

        self.now = 1000
        self.peer = self.trial.chart = CorrectionChart(self.route.ehr_issuer, self.trial.schema)
        self.open_site()
        uid = self.service.confirm(self.compare())["link_id"]
        return self.peer.request(uid, dict(legal_name=synthetic_legal_name(corrected=True)))

    def _submit(self, message):
        return self._corrections().receive(message, access=self.peer.access("patient-1"))

    def _queue(self):
        journal = self._corrections().journal
        with journal.transaction():
            return list(journal.open_corrections(self.route, "patient-1"))

    def test_native_correction_retries_keep_original_receipt_and_one_encrypted_assignment(self):
        message = self._proposal()
        ack = self._submit(message)
        self.assertEqual(ack["payload"]["result"], "received")
        self.now += 10
        self.assertEqual(ack, self._submit(message))
        retry = dict(message, message_id=str(uuid4()))
        self.assertEqual(self._submit(retry)["correlation_id"], retry["message_id"])
        row, = self._queue()
        self.assertEqual((row["received"], row["due"], row["message_id"]), (1000, 1060, message["message_id"]))
        self.assertEqual(self._corrections()._body(row), message["payload"])
        for table in ("ehr_patient_correction", "ehr_patient_review_receipt"):
            raw = str(self.db.execute(f"SELECT * FROM {table}").fetchall())
            for private in ("Synthetic-Corrected", "registrar-1", "patient-1", "synthetic-controller"):
                self.assertNotIn(private, raw)

    def test_native_correction_different_body_cannot_replace_same_request(self):
        message = self._proposal()
        self._submit(message)
        payload = dict(message["payload"], source="intake_submission")
        for mid in (message["message_id"], str(uuid4())):
            with self.assertRaises(EhrRefusal):
                self._submit(dict(message, message_id=mid, payload=payload))
        row, = self._queue()
        self.assertEqual(self._corrections()._body(row), message["payload"])

    def test_native_correction_cannot_move_office_or_patient(self):
        self._submit(self._proposal())
        row, = self._queue()
        remote = replace(self.route, office_id="elsewhere")
        journal = self._corrections(route=remote).journal
        with journal.transaction():
            self.assertIsNone(journal.correction(row["work_id"]))
            self.assertFalse(list(journal.open_corrections(remote, "patient-1")))
            with self.assertRaises(EhrRefusal):
                journal.request_by_issuer(self.route.ehr_issuer, row["request_id"])
        journal = self._corrections().journal
        with journal.transaction():
            self.assertFalse(list(journal.open_corrections(self.route, "patient-2")))

    def test_native_correction_deadline_survives_reopen_and_raises_only_once(self):
        self._submit(self._proposal())
        self.now = 1059
        self.assertEqual(self._corrections().escalate(), 0)
        self.now += 1
        self.assertEqual(self._corrections().escalate(), 1)
        self.assertEqual(self._corrections().escalate(), 0)
        row, = self._queue()
        self.assertEqual(row["raised"], {"synthetic-cover": 1060, "synthetic-controller": 1060})

    def test_native_correction_rollback_cannot_lose_one_recipient(self):
        self._submit(self._proposal())
        self.now += 60
        service = self._corrections()
        original = service.journal.raise_work

        def interrupt(*args):
            original(*args)
            raise RuntimeError()

        with patch.object(service.journal, "raise_work", interrupt), self.assertRaises(RuntimeError):
            service.escalate()
        self.assertFalse(self._queue()[0]["raised"])
        self.assertEqual(self._corrections().escalate(), 1)

    def test_native_correction_refuses_changed_timer_or_swapped_evidence(self):
        self._submit(self._proposal())
        self.db.execute("UPDATE ehr_patient_correction SET due=1")
        self.db.commit()
        with self.assertRaises(EhrRefusal):
            self._corrections().escalate()
        self.db.execute("UPDATE ehr_patient_correction SET evidence=(SELECT evidence FROM ehr_patient_link LIMIT 1)")
        self.db.commit()
        with self.assertRaises(EhrRefusal):
            self._queue()

    def test_native_correction_revocation_after_escalation_closes_without_notice(self):
        message = self._proposal()
        self._submit(message)
        self.now += 61
        self.assertEqual(self._corrections().escalate(), 1)
        row, = self._queue()
        self._revoke_delivery(message["link_id"])
        self.assertFalse(self._queue())
        self.assertEqual(self._corrections().escalate(), 0)
        journal = self._corrections().journal
        with journal.transaction():
            closed = journal.correction(row["work_id"])
        self.assertEqual((closed["state"], closed["reason"]), ("closed_unapplied", "revoked"))
        self.assertNotIn("notice", closed)
        after = self._submit(dict(message, message_id=str(uuid4())))
        self.assertEqual(after["payload"]["reject_reason"], "link_revoked")

    def test_native_correction_on_never_confirmed_link_closes_with_the_review(self):
        from ehr_correction_fixture import CorrectionChart
        from open_practice.registry.ehr_corrections import REQUEST

        self.now = 1000
        self.peer = self.trial.chart = CorrectionChart(self.route.ehr_issuer, self.trial.schema)
        self.peer.patients["OC-1"]["birth_date"] = None
        self.open_site()
        receipt = self.service.confirm(self.compare())
        self.assertEqual(receipt["status"], "identity_review")
        uid = receipt["link_id"]
        body = dict(request_id=str(uuid4()), fields=["birth_date"], source="ehr_staff_edit")
        self.assertEqual(self._submit(self.peer._send(uid, REQUEST, body))["payload"]["result"], "received")
        row, = self._queue()
        self.now += 60
        self.assertEqual(self._corrections().escalate(), 1)
        notice = self.peer.resolve(uid, "revoked")
        self.snapshot, self.version = {}, 1
        self.assertEqual(self._receive_review(notice)["payload"]["result"], "received")
        journal = self._corrections().journal
        with journal.transaction():
            closed = journal.correction(row["work_id"])
        self.assertEqual(closed["reason"], "revoked")
        self.assertNotIn("notice", closed)

    def test_native_correction_batch_does_not_starve_the_next_eligible_item(self):
        message = self._proposal()
        self._submit(message)
        service = self._corrections()
        journal = service.journal
        with journal.transaction():
            row = journal.entry(message["link_id"])
            for _ in range(100):
                self.now += 1
                service._record(row, dict(message, message_id=str(uuid4()),
                                          payload=dict(message["payload"], request_id=str(uuid4()))))
        with journal.transaction():
            reads = []
            journal.cursor.connection.set_trace_callback(reads.append)
            items = list(journal.open_corrections(self.route, "patient-1"))
            self.assertEqual(len(items), 101)
            self.assertLessEqual(len(reads), 4)
        self.now = 1200

        def eligible(item):
            if item["work_id"] == items[-1]["work_id"]:
                return True
            journal.defer(item["work_id"], self.now)
            return False

        self.assertEqual(service.escalate(eligible=eligible), 0)
        self.now += 60
        self.assertEqual(service.escalate(eligible=eligible), 1)
        self.assertEqual(service.escalate(), 100)
        self.assertEqual(service.escalate(), 0)
        self.assertEqual([i["due"] for i in self._queue()], list(range(1060, 1161)))

    def test_native_correction_external_withdrawal_preserves_decision_and_suppresses_delivery(self):
        from open_practice.registry.ehr_review import CORRECTION, _message

        message = self._proposal()
        self._submit(message)
        item, = self._queue()
        journal = self._corrections().journal
        with journal.transaction():
            row = journal.entry(message["link_id"])
            notice = _message(row, CORRECTION, dict(request_id=item["request_id"], outcome="declined",
                              decline_reason="source_value_verified"), correlation=message["message_id"])
            journal.resolve_correction(item["work_id"], notice, "registrar-1", self.now, "signature", None)
        self._revoke_delivery(item["link_id"])
        self.assertEqual(self._corrections().escalate(), 0)
        with journal.transaction():
            saved = journal.correction(item["work_id"])
            self.assertEqual((saved["state"], saved["delivery"]), ("declined", "suppressed"))
            self.assertEqual(saved["notice"], notice)

    def _declined_notice(self, *, invalid_signature=False, request=None):
        from open_practice.registry.ehr_review import CORRECTION, _message

        from importlib import import_module

        recovery = import_module("open_practice.registry.recovery")
        self.enterContext(patch.object(recovery, "frappe", self.site))
        message = request or self._proposal()
        self._submit(message)
        item, = self._queue()
        service = self._corrections()
        journal = service.journal
        with journal.transaction():
            row = journal.entry(message["link_id"])
            notice = _message(row, CORRECTION, dict(request_id=item["request_id"], outcome="declined",
                              decline_reason="source_value_verified"), correlation=message["message_id"])
            signature = service.tokens.fingerprint("resolution", notice)
            journal.resolve_correction(item["work_id"], notice, "registrar-1", self.now,
                                       "wrong" if invalid_signature else signature, None)
        return notice

    def _saved_resolution(self, mid):
        saved, = self.db.execute("SELECT evidence FROM ehr_patient_correction WHERE resolution=?", (mid,)).fetchone()
        return self.journal._decode(saved)

    def test_native_notice_restarts_with_same_envelope_and_idempotent_receipt(self):
        message = self._declined_notice()
        mid = message["message_id"]
        accept = self.peer.accept

        def lost(sent):
            self.assertEqual(sent, message)
            accept(sent)
            raise TimeoutError()

        with patch.object(self.peer, "accept", lost):
            self.assertEqual(self._worker().resolutions.drain(limit=1), ["queued"])
        again = self._worker().resolutions
        self.assertEqual(again.deliver(mid), "received")
        self.assertEqual(again.drain(limit=3), [])
        self.assertEqual(self._saved_resolution(mid)["attempts"], 2)
        self.assertEqual(self.peer.outcomes, {message["payload"]["request_id"]: "declined"})
        original, ack = self.peer.receipts[mid]
        self.assertEqual(original, message)
        access = self.peer.access("patient-1")
        self.assertEqual(again.acknowledge(ack, access=access), "received")
        with self.assertRaises(EhrRefusal):
            again.acknowledge(dict(ack, payload=dict(ack["payload"], result="rejected",
                                                     reject_reason="unauthorized")), access=access)
        with self.assertRaises(EhrRefusal):
            again.acknowledge(dict(ack, message_id=str(uuid4())), access=access)

    def test_native_notice_lease_excludes_concurrent_send_and_recovers_after_crash(self):
        sent = self._declined_notice()
        mid = sent["message_id"]
        accept = self.peer.accept

        def crash(message):
            self.assertEqual(self._worker().resolutions.deliver(mid), "skipped")
            self.assertEqual(self._worker().resolutions.drain(limit=1), [])
            accept(message)
            raise RuntimeError("synthetic-response-text")

        with patch("open_practice.registry.ehr_resolution_delivery.time", return_value=2000) as clock:
            with patch.object(self.peer, "accept", crash), self.assertRaises(RuntimeError) as caught:
                self._worker().resolutions.deliver(mid)
            self.assertEqual(str(caught.exception), "Correction exchange interrupted.")
            self.assertIsNone(caught.exception.__context__)
            clock.return_value += 29
            self.assertEqual(self._worker().resolutions.drain(limit=1), [])
            clock.return_value += 1
            self.assertEqual(self._worker().resolutions.drain(limit=1), ["received"])
        self.assertEqual(self._saved_resolution(mid)["notice"], sent)

    def test_native_notice_rejects_unbound_premature_and_changed_ack(self):
        message = self._declined_notice()
        mid = message["message_id"]
        worker = self._worker().resolutions
        access = self.peer.access("patient-1")
        ack = self.peer._send(message["link_id"], "message.ack", dict(acked_message_id=mid, result="received"),
                              correlation_id=mid)
        with self.assertRaises(EhrRefusal):
            worker.acknowledge(ack, access=access)
        with patch.object(self.peer, "accept", side_effect=TimeoutError):
            self.assertEqual(worker.deliver(mid), "queued")
        for update in (dict(correlation_id=str(uuid4())), dict(link_id=str(uuid4())), dict(message_id=mid),
                       dict(issuer="another-ehr"), dict(payload=dict(ack["payload"], result="rejected")),
                       dict(payload=dict(ack["payload"], acked_message_id=str(uuid4())))):
            with self.assertRaises(EhrRefusal):
                worker.acknowledge(dict(ack, **update), access=access)
        for invalid in (replace(access, subject="someone-else"), replace(access, purpose="clinical"),
                        replace(access, route=replace(self.route, office_id="elsewhere"))):
            with self.assertRaises(EhrRefusal):
                worker.acknowledge(ack, access=invalid)
        self.assertEqual(self._saved_resolution(mid)["delivery"], "queued")
        self.assertEqual(worker.acknowledge(ack, access=access), "received")

    def test_native_notice_wrong_inline_reply_cannot_settle_another_outstanding_request(self):
        first = self._declined_notice()
        other = self.peer.request(first["link_id"], dict(birth_date="1990-05-03"))
        second = self._declined_notice(request=other)
        with patch.object(self.peer, "accept", side_effect=TimeoutError):
            self.assertEqual(self._worker().resolutions.deliver(first["message_id"]), "queued")
        wrong = self.peer.accept(first)
        with patch.object(self.peer, "accept", return_value=wrong):
            self.assertEqual(self._worker().resolutions.deliver(second["message_id"]), "queued")
        self.assertEqual(self._worker().resolutions.drain(limit=2), ["received", "received"])

    def test_native_notice_rollback_and_coded_rejection_preserve_staff_decision(self):
        from open_practice.registry.ehr_hold_store import ReviewJournal

        notice = self._declined_notice()
        mid = notice["message_id"]
        ack = self.peer._send(notice["link_id"], "message.ack",
                              dict(acked_message_id=mid, result="rejected", reject_reason="link_unknown"),
                              correlation_id=mid)
        with patch.object(self.peer, "accept", return_value=ack), \
                patch.object(ReviewJournal, "remember_review", side_effect=RuntimeError), self.assertRaises(RuntimeError):
            self._worker().resolutions.deliver(mid)
        self.assertEqual(self._saved_resolution(mid)["delivery"], "queued")
        self.assertEqual(self._worker().resolutions.acknowledge(ack, access=self.peer.access("patient-1")), "rejected")
        item = self._saved_resolution(mid)
        self.assertEqual((item["state"], item["delivery"]), ("declined", "rejected"))
        evidence, = self.db.execute("SELECT evidence FROM ehr_patient_review_receipt WHERE message_id=?",
                                    (ack["message_id"],)).fetchone()
        self.assertEqual(self.journal._decode(evidence)["notice"], ack)
        self.assertEqual(self._worker().resolutions.drain(limit=1), [])

    def test_native_notice_exhaustion_is_owned_and_late_reply_settles(self):
        notice = self._declined_notice()
        mid = notice["message_id"]
        with patch.object(self.peer, "accept", side_effect=TimeoutError) as send:
            self.assertEqual(self._worker(limit=1).resolutions.deliver(mid), "work")
            self.assertEqual(self._worker().resolutions.drain(limit=1), [])
            self.assertEqual(send.call_count, 1)
        item = self._saved_resolution(mid)
        self.assertEqual((item["delivery_owner"], item["delivery"]), ("registrar-1", "work"))
        self.assertEqual(self._worker().resolutions.follow_up(), [dict(message_id=mid, owner="registrar-1")])
        self.assertEqual(self._worker(route=replace(self.route, office_id="other")).resolutions.follow_up(), [])
        ack = self.peer.accept(notice)
        self.assertEqual(self._worker().resolutions.acknowledge(ack, access=self.peer.access("patient-1")), "received")
        self.assertEqual(self._worker().resolutions.follow_up(), [])

    def test_native_notice_revocation_during_negotiation_stops_dispatch(self):
        notice = self._declined_notice()
        access = self.peer.access("patient-1")

        def revoke(_):
            self._revoke_delivery(notice["link_id"])
            return access

        with patch.object(self.peer, "access", revoke), patch.object(self.peer, "accept", side_effect=AssertionError):
            self.assertEqual(self._worker().resolutions.drain(limit=2), ["skipped"])
        self.assertEqual(self._saved_resolution(notice["message_id"])["delivery"], "suppressed")

    def test_native_notice_exhausted_work_closed_on_separate_withdrawal(self):
        notice = self._declined_notice()
        mid = notice["message_id"]
        with patch.object(self.peer, "accept", side_effect=TimeoutError):
            self.assertEqual(self._worker(limit=1).resolutions.deliver(mid), "work")
        self._revoke_delivery(notice["link_id"])
        self.assertEqual(self._corrections().escalate(), 0)
        self.assertEqual(self._saved_resolution(mid)["delivery"], "suppressed")
        self.assertEqual(self._worker().resolutions.follow_up(), [])
        with self.assertRaises(EhrRefusal):
            self._worker().resolutions.acknowledge(self.peer.accept(notice), access=self.peer.access("patient-1"))

    def test_native_notice_wrong_office_or_channel_never_dispatches(self):
        notice = self._declined_notice()
        mid = notice["message_id"]
        remote = self._worker(route=replace(self.route, office_id="elsewhere")).resolutions
        with patch.object(self.peer, "accept", side_effect=AssertionError):
            self.assertEqual(remote.drain(limit=2), [])
            self.assertEqual(remote.deliver(mid), "skipped")
            invalid = replace(self.peer.access("patient-1"), subject="another")
            with patch.object(self.peer, "access", return_value=invalid):
                self.assertEqual(self._worker().resolutions.deliver(mid), "queued")
        self.assertFalse(self._saved_resolution(mid).get("dispatched"))
        self.assertEqual(self._worker().resolutions.deliver(mid), "received")

    def test_native_notice_must_match_signed_resolution(self):
        notice = self._declined_notice(invalid_signature=True)
        second = self._declined_notice(request=self.peer.request(notice["link_id"], dict(birth_date="1990-06-01")))
        self.assertCountEqual(self._worker().resolutions.drain(limit=2), ["work", "received"])
        self.assertEqual(self._worker().resolutions.drain(limit=2), [])
        self.assertIn(second["message_id"], self.peer.receipts)
        self.assertNotIn(notice["message_id"], self.peer.receipts)
        self.assertFalse(self._saved_resolution(notice["message_id"]).get("dispatched"))

    def test_native_notice_corrupt_first_record_cannot_starve_other_work(self):
        first = self._declined_notice()
        other = self.peer.request(first["link_id"], dict(birth_date="1990-06-04"))
        second = self._declined_notice(request=other)
        self.db.execute("UPDATE ehr_patient_correction SET evidence='damaged' WHERE resolution=?",
                        (first["message_id"],))
        self.db.execute("UPDATE ehr_patient_correction SET checked_at=1 WHERE resolution=?", (second["message_id"],))
        self.db.commit()
        with patch("open_practice.registry.ehr_resolution_delivery.time", return_value=2100):
            self.assertEqual(self._worker().resolutions.drain(limit=1), ["blocked"])
            self.assertEqual(self._worker().resolutions.drain(limit=1), ["received"])
        self.assertNotIn(first["message_id"], self.peer.receipts)
        self.assertIn(second["message_id"], self.peer.receipts)

    def test_native_notice_slow_negotiation_is_bounded(self):
        notice = self._declined_notice()
        mid = notice["message_id"]
        access = self.peer.access
        with patch("open_practice.registry.ehr_resolution_delivery.time", return_value=2000) as clock:
            def slow(subject):
                clock.return_value += 31
                return access(subject)

            with patch.object(self.peer, "access", slow), patch.object(self.peer, "accept", side_effect=AssertionError):
                self.assertEqual(self._worker(limit=1).resolutions.deliver(mid), "work")
            self.assertFalse(self._saved_resolution(mid).get("dispatched"))
            self.assertEqual(self._worker().resolutions.follow_up(), [dict(message_id=mid, owner="registrar-1")])

    def test_native_notice_late_predecessor_cannot_overwrite_completed_successor(self):
        notice = self._declined_notice()
        mid = notice["message_id"]
        access = self.peer.access
        with patch("open_practice.registry.ehr_resolution_delivery.time", return_value=2000) as clock:
            def slow(subject):
                clock.return_value += 31
                with patch.object(self.peer, "access", access):
                    self.assertEqual(self._worker().resolutions.deliver(mid), "received")
                return access(subject)

            with patch.object(self.peer, "access", slow):
                self.assertEqual(self._worker().resolutions.deliver(mid), "skipped")
            self.assertEqual(self._saved_resolution(mid)["delivery"], "received")
            self.assertEqual(self._saved_resolution(mid)["attempts"], 2)

    def test_native_notice_quarantine_guards_old_worker_and_inflight_negotiation(self):
        from open_practice.registry.recovery import RecoveryUnavailable

        notice = self._declined_notice()
        mid = notice["message_id"]
        worker = self._worker().resolutions
        self.site.flags = SimpleNamespace()
        initial = self._saved_resolution(mid)
        access = self.peer.access("patient-1")
        with patch.dict(self.site.conf, registry_recovery_quarantine=1), \
                patch.object(self.peer, "access", side_effect=AssertionError):
            for action in (lambda: worker.drain(limit=1), lambda: worker.deliver(mid),
                           lambda: worker.acknowledge({}, access=access), worker.follow_up):
                with self.assertRaises(RecoveryUnavailable):
                    action()
        self.assertEqual(self._saved_resolution(mid), initial)

        def quarantine(_):
            self.site.conf["registry_recovery_quarantine"] = 1
            return access

        with patch("open_practice.registry.ehr_resolution_delivery.time", return_value=2000) as clock:
            with patch.dict(self.site.conf), patch.object(self.peer, "access", quarantine), \
                    self.assertRaises(RecoveryUnavailable):
                worker.deliver(mid)
            self.assertNotIn(mid, self.peer.receipts)
            clock.return_value += 31
            self.assertEqual(worker.drain(limit=1), ["received"])

    def _calendar_version(self, uid, snapshot, ordinal):
        from open_practice.registry.ehr_calendar import _publish_version

        with self.journal.transaction():
            return _publish_version(self.journal, self.journal.entry(uid), snapshot, ordinal, "registrar-1")

    def test_calendar_retry_same_version_after_history_repair(self):
        uid, key = self._pending_update()
        self.assertEqual(self._worker().deliver(key), "applied")
        saved = self._jobs()[0][3]
        snapshot = dict(self.peer.applied[uid], preferred_name="Synthetic-Repaired")
        self.db.execute("UPDATE ehr_patient_link_outbox SET sealed='invalid'")
        self.db.commit()
        for _ in range(2):
            self.assertEqual(self._calendar_version(uid, snapshot, 3), "blocked")
        self.assertEqual(len(self._jobs()), 2)
        self.assertEqual(self._job_state(self._jobs()[-1][0]), ("blocked", 0, "registrar-1"))
        self.db.execute("UPDATE ehr_patient_link_outbox SET sealed=? WHERE message_id=?", (saved, key))
        self.db.commit()
        self.assertEqual(self._calendar_version(uid, snapshot, 3), "queued")
        self.assertEqual(self._calendar_version(uid, snapshot, 3), "unchanged")
        self.assertEqual(self._worker().drain(limit=3), ["applied"])
        self.assertEqual(self.peer.applied[uid], snapshot)

    def test_calendar_skips_other_offices_before_limiting_the_page(self):
        from open_practice.registry.ehr_calendar import _due

        uid, _ = self._pending_update()
        self.db.execute("CREATE TABLE ehr_registry_link_index (link_id TEXT PRIMARY KEY, calendar_due INTEGER, "
                        "calendar_route TEXT)")
        for n in range(65):
            other = f"other-{n}"
            self.db.execute("INSERT INTO ehr_patient_link(pair,patient_key,link_id,request_id,state,evidence) "
                            "VALUES(?,?,?,?,?,?)", (self.journal.pair, other, other, other, "identity_review", ""))
            self.db.execute("INSERT INTO ehr_registry_link_index VALUES (?,0,'elsewhere')", (other,))
        self.db.execute("INSERT INTO ehr_registry_link_index VALUES (?,1,?)", (uid, self.journal.route_key()))
        self.db.commit()
        due = _due(self.journal, 1, [self.journal.route_key()])
        self.assertEqual([r[0] for r in due], [uid])

    def test_calendar_enabled_pass_crosses_midnight_and_refreshes_activity(self):
        from contextlib import contextmanager
        from datetime import datetime, timezone
        from open_practice.registry import audit, ehr_calendar as calendar, recovery

        uid, _ = self._pending_update()
        original = self.journal._decode(self._jobs()[0][3])["payload"]["snapshot"]
        self.db.execute("CREATE TABLE ehr_registry_link_index (link_id TEXT PRIMARY KEY, calendar_due INTEGER, "
                        "calendar_route TEXT, patient_key TEXT)")
        self.db.execute("INSERT INTO ehr_registry_link_index VALUES (?,0,?,?)",
                        (uid, self.journal.route_key(), "binding"))
        self.db.commit()
        self.site.conf["registry_ehr_calendar_owners"] = {self.route.practice_id: {self.route.office_id: "registrar-1"}}
        local = datetime(2026, 3, 8, tzinfo=timezone.utc)
        clock = self.enterContext(patch.object(calendar, "time", return_value=int(local.timestamp()) - 1))
        self.enterContext(patch.object(calendar.fact_commands, "practice_local_time", return_value=local))
        self.enterContext(patch.object(recovery, "require_serving"))
        self.enterContext(patch.object(audit, "_master_key", return_value=self.key))
        self.enterContext(patch.object(calendar, "_version", return_value=3))
        self.enterContext(patch.object(calendar, "_require_office"))
        self.enterContext(patch.object(calendar, "_project", side_effect=lambda person, day: dict(
            original, administrative_status="active" if person["active"] else "inactive")))
        read = self.enterContext(patch.object(calendar, "_bound_patient", return_value=dict(
            patient_id="patient-1", active=False)))

        @contextmanager
        def locked(route, patient, owner):
            with self.db:
                yield "binding", dict(patient_id=patient, active=True)

        self.enterContext(patch.object(calendar, "registry_transaction", locked))
        self.site.db.transaction_writes = 0
        self.site.db._cursor = self.db.cursor(Cursor)
        with patch.dict(sys.modules, frappe=self.site):
            self.assertEqual(calendar.publish_due(), {"queued": 1})
            read.assert_called_once_with(self.route, "patient-1")
            clock.return_value += 2
            self.assertEqual(calendar.publish_due(), {})
        sent = self.journal._decode(self._jobs()[-1][3])["payload"]
        self.assertEqual(sent["snapshot"]["administrative_status"], "inactive")
        self.assertEqual(sent["changed_fields"], ["administrative_status"])

    def test_calendar_off_by_default_does_not_require_exchange(self):
        from open_practice.registry.ehr_calendar import publish_due

        self.site.conf.clear()
        self.assertEqual(publish_due(), {})

    def test_calendar_requires_office_owner_and_private_site_key(self):
        from open_practice.registry.ehr_calendar import _routes

        for bad in (True, {"practice": {}}, {"practice": {"office": " "}}, {"practice": {"office": 123}}):
            with self.subTest(bad=bad), self.assertRaises(EhrRefusal):
                _routes(bad)
        del self.site.conf["registry_ehr_journal_key"]
        with self.assertRaises(EhrRefusal):
            _routes({"practice": {"office": "registrar-1"}})

    def test_calendar_versions_use_last_queued_envelope_and_skip_duplicate_ticks(self):
        uid, _ = self._pending_update()
        original = self.journal._decode(self._jobs()[0][3])["payload"]["snapshot"]
        changed = {**original, "confidential_communication": {"restrictions": ["no_voicemail"]}}
        self.assertEqual(self._calendar_version(uid, original, 2), "unchanged")
        self.assertEqual(self._calendar_version(uid, changed, 3), "queued")
        before = self._jobs()
        self.open_site()
        self.assertEqual(self._calendar_version(uid, changed, 3), "unchanged")
        self.assertEqual(self._jobs(), before)
        sent = self.journal._decode(before[-1][-1])["payload"]
        self.assertEqual(sent["changed_fields"], ["confidential_communication"])
        self.assertFalse(sent["identity_significant"])
        self.assertEqual(sent["provenance"]["source"], "integration")
        self.assertNotEqual(sent["provenance"]["actor_ref"], "registrar-1")

    def test_calendar_prevents_regression_behind_queued_version(self):
        uid, _ = self._pending_update()
        with self.assertRaises(EhrRefusal):
            self._calendar_version(uid, self.peer.applied[uid], 1)
        self.assertEqual(len(self._jobs()), 1)

    def test_calendar_conflict_blocks_prior_update_and_recovers_once(self):
        uid, key = self._pending_update()
        original = self.journal._decode(self._jobs()[0][3])["payload"]["snapshot"]
        self.assertEqual(self._calendar_version(uid, None, 3), "blocked")
        self.assertEqual(self._job_state(key)[0], "withheld")
        self.assertEqual(self._job_state(self._jobs()[-1][0]), ("blocked", 0, "registrar-1"))
        self.assertEqual(self._calendar_version(uid, None, 3), "unchanged")
        self.assertEqual(self._calendar_version(uid, original, 4), "queued")
        self.assertEqual(self._worker().drain(limit=10), ["applied"])
        self.assertEqual(self.peer.applied[uid], original)
        self.assertEqual(self._calendar_version(uid, original, 4), "unchanged")

    def test_calendar_does_not_resolve_a_hold_or_a_rejection(self):
        uid, decision = self._decision("reject")
        before = self._jobs()
        self.assertEqual(self._calendar_version(uid, self.snapshot, self.version + 1), "held")
        self._receive_review(decision)
        self.assertEqual(self._calendar_version(uid, self.snapshot, self.version + 2), "held")
        self.assertEqual(self._jobs(), before)
        self.assertTrue(self.journal.entry(uid)["rejection"])

    def test_calendar_due_filter_and_retry_do_not_overwrite_completed_check(self):
        from open_practice.registry.ehr_calendar import _defer, _due

        uid, _ = self._pending_update()
        self.db.execute("CREATE TABLE ehr_registry_link_index (link_id TEXT PRIMARY KEY, calendar_due INTEGER, calendar_route TEXT)")
        self.db.execute("INSERT INTO ehr_registry_link_index VALUES (?,?,NULL)", (uid, 123))
        from open_practice.registry.ehr_calendar import _adopt
        routes = [self.journal.route_key()]
        self.db.commit()
        self.assertEqual(_adopt(self.journal, 123), 0)
        self.assertFalse(_due(self.journal, 122, routes))
        self.assertEqual([r[0] for r in _due(self.journal, 123, routes)], [uid])
        _defer(self.journal, uid, 123)
        _defer(self.journal, uid, 124)
        self.assertFalse(_due(self.journal, 422, routes))
        self.assertEqual(len(_due(self.journal, 423, routes)), 1)
        self._revoke_delivery(uid)
        self.assertFalse(_due(self.journal, 424, routes))

    def test_delivery_adopts_old_recovery_envelope_without_changing_bytes(self):
        uid, key = self._pending_update()
        before = self._jobs()
        self.db.execute("UPDATE ehr_patient_link_outbox SET route_key=NULL")
        self.db.commit()
        self.assertEqual(self._worker(route=replace(self.route, office_id="office-2")).drain(limit=2), [])
        self.assertEqual(self._worker().drain(limit=1), ["applied"])
        self.assertEqual(self._jobs(), before)
        self.assertEqual(self.peer.updates[0]["message_id"], key)
        self.assertEqual(self.peer.versions[uid], 2)
        self.assertEqual(self._worker().drain(limit=1), [])

    def test_delivery_dropped_reply_retries_exact_envelope_once_after_reopen(self):
        uid, key = self._pending_update()
        publish = self.peer.publish

        def lost(message):
            publish(message)
            raise TimeoutError()

        with patch.object(self.peer, "publish", lost):
            self.assertEqual(self._worker().drain(limit=5), ["pending"])
        self.assertEqual(self._worker().deliver(key), "duplicate")
        self.assertEqual(self.peer.updates[0], self.peer.updates[1])
        self.assertEqual(self._job_state(key), ("acknowledged", 2, None))
        self.assertEqual(self._worker().deliver(key), "skipped")
        self.assertEqual(self.peer.versions[uid], 2)

    def test_delivery_rejects_mismatched_subject_link_version_and_correlation(self):
        uid, key = self._pending_update()
        sent, _, _ = self._worker()._reserve(key)
        reply = self.peer.publish(sent)
        access = self.peer.access("patient-1")
        with self.assertRaises(EhrRefusal):
            self._worker().acknowledge(reply, access=access)
        self.db.execute("UPDATE ehr_patient_link_outbox SET expires=0")
        self.db.commit()
        with patch.object(self.peer, "publish", side_effect=OSError):
            self.assertEqual(self._worker().deliver(key), "pending")
        for field, value in [("link_id", str(uuid4())), ("issuer", "wrong-chart"),
                             ("correlation_id", str(uuid4())), ("subject", {}),
                             ("payload", dict(reply["payload"], demographic_version=4)),
                             ("payload", dict(reply["payload"], acked_message_id=str(uuid4())))]:
            with self.subTest(field=field), self.assertRaises(EhrRefusal):
                self._worker().acknowledge(dict(reply, **{field: value}), access=access)
        self.assertFalse(self.db.execute("SELECT 1 FROM ehr_patient_update_receipt").fetchone())
        self.assertEqual(self._job_state(key), ("pending", 2, None))
        self.assertEqual(self._worker().acknowledge(reply, access=access), "applied")
        self.assertEqual(self.journal.receipt(uid)["status"], "active")

    def test_delivery_replays_identical_ack_and_rejects_changed_result(self):
        _, key = self._pending_update()
        sent = []
        publish = self.peer.publish

        def save(message):
            sent.append(publish(message))
            return sent[-1]

        with patch.object(self.peer, "publish", save):
            self.assertEqual(self._worker().deliver(key), "applied")
        ack, = sent
        access = self.peer.access("patient-1")
        self.assertEqual(self._worker().acknowledge(ack, access=access), "applied")
        with self.assertRaises(EhrRefusal):
            self._worker().acknowledge(dict(ack, payload=dict(ack["payload"], result="duplicate")), access=access)
        self.assertEqual(self.db.execute("SELECT original,result FROM ehr_patient_update_receipt").fetchall(),
                         [(key, "applied")])

    def test_delivery_retry_budget_hands_off_one_roster_task(self):
        _, key = self._pending_update()
        with patch.object(self.peer, "publish", side_effect=TimeoutError):
            self.assertEqual(self._worker(limit=2).deliver(key), "pending")
            self.assertEqual(self._worker(limit=2).deliver(key), "work")
        self.assertEqual(self._worker().drain(limit=4), [])
        self.assertEqual(self._job_state(key), ("work", 2, "registrar-1"))

    def test_delivery_lease_prevents_double_reservation_then_reuses_original_message(self):
        _, key = self._pending_update()
        sent, attempt, _ = self._worker()._reserve(key)
        self.assertEqual(self._worker().deliver(key), "skipped")
        self.db.execute("UPDATE ehr_patient_link_outbox SET expires=0")
        self.db.commit()
        self.assertEqual(self._worker().deliver(key), "applied")
        self.assertEqual(self.peer.updates, [sent])
        worker = self._worker()
        with worker.store.transaction():
            self.assertEqual(worker.store.failed(key, attempt, 1), "acknowledged")

    def test_delivery_suppresses_revoked_link_before_retry(self):
        uid, key = self._pending_update()
        with patch.object(self.peer, "publish", side_effect=TimeoutError):
            self.assertEqual(self._worker().deliver(key), "pending")
        self._revoke_delivery(uid)
        with patch.object(self.peer, "access", side_effect=AssertionError):
            self.assertEqual(self._worker().drain(limit=1), ["skipped"])
        self.assertEqual(self._job_state(key), ("suppressed", 1, None))
        self.assertFalse(self.peer.updates)

    def test_delivery_rechecks_revocation_after_channel_access(self):
        uid, key = self._pending_update()
        access = self.peer.access

        def revoke(patient):
            self._revoke_delivery(uid)
            return access(patient)

        with patch.object(self.peer, "access", revoke):
            self.assertEqual(self._worker().deliver(key), "skipped")
        self.assertEqual(self._job_state(key)[0], "suppressed")
        self.assertFalse(self.peer.updates)

    def test_delivery_routes_cannot_claim_another_offices_job(self):
        _, key = self._pending_update()
        for route in (replace(self.route, practice_id="elsewhere"), replace(self.route, office_id="elsewhere")):
            worker = self._worker(route=route)
            self.assertEqual(worker.drain(limit=10), [])
            self.assertEqual(worker.deliver(key), "skipped")
        self.assertEqual(self._job_state(key), ("pending", 0, None))

    def test_delivery_unreadable_body_is_not_sent(self):
        _, key = self._pending_update()
        self.db.execute("UPDATE ehr_patient_link_outbox SET sealed='invalid'")
        self.db.commit()
        self.assertEqual(self._worker().deliver(key), "skipped")
        self.assertEqual(self._job_state(key), ("work", 0, "registrar-1"))
        self.assertFalse(self.peer.updates)

    def test_delivery_non_ascii_corruption_isolated_from_next_job(self):
        _, key = self._pending_update()
        sent = json.loads(self.journal.cipher.decrypt(self._jobs()[0][3].encode()))
        sent["message_id"] = str(uuid4())
        sent["payload"]["demographic_version"] += 1
        self.db.execute("UPDATE ehr_patient_link_outbox SET sealed=?", ("bad-\u00ff",))
        self.db.commit()
        with self.journal.transaction():
            self.journal.enqueue(sent)
        self.assertEqual(self._worker().drain(limit=2), ["skipped", "applied"])
        self.assertEqual(self._job_state(key), ("work", 0, "registrar-1"))
        self.assertEqual(self.peer.updates, [sent])

    def test_delivery_records_rejection_once_without_changing_link(self):
        uid, key = self._pending_update()

        def reject(message):
            return self.peer._send(uid, "demographics.ack", dict(
                acked_message_id=key, demographic_version=message["payload"]["demographic_version"],
                result="rejected", reject_reason="version_content_conflict"), correlation_id=key)

        with patch.object(self.peer, "publish", reject):
            self.assertEqual(self._worker().deliver(key), "rejected")
        self.assertEqual(self._worker().drain(limit=2), [])
        self.assertEqual(self.db.execute("SELECT result,reason FROM ehr_patient_update_receipt").fetchall(),
                         [("rejected", "version_content_conflict")])
        self.assertEqual(self.journal.receipt(uid)["status"], "active")

    def test_delivery_late_birth_date_hold_during_privacy_block_keeps_target_reserved(self):
        uid, key = self._pending_update()
        self.peer.applied[uid]["birth_date"] = "1990-04-06"
        send = self.peer.publish

        def interrupted(message):
            reply = send(message)
            self.db.execute("UPDATE ehr_patient_link_outbox SET state='withheld',lease=NULL WHERE message_id=?", (key,))
            self.db.commit()
            return reply

        with patch.object(self.peer, "publish", interrupted):
            self.assertEqual(self._worker().deliver(key), "identity_review")
        self.assertEqual(self.journal.receipt(uid)["status"], "identity_review")
        self.db.execute("DELETE FROM ehr_patient_link_outbox WHERE link_id=?", (uid,))
        self.db.execute("DELETE FROM ehr_patient_link_hold WHERE link_id=?", (uid,))
        self.db.commit()
        self.trial.patients["p2"] = dict(self.trial.patients["patient-1"], patient_id="p2")
        independent = ChartDouble(self.route.ehr_issuer, self.trial.schema)
        self.service = self.trial.service(independent)
        with self.assertRaises(EhrRefusal):
            self.service.confirm(self.compare("p2"))
        self.assertEqual(independent.requests, [])

    def test_delivery_identity_hold_reserves_chart_and_stops_later_jobs(self):
        uid, key = self._pending_update()
        self.peer.applied[uid]["birth_date"] = "1990-04-06"
        self.assertEqual(self._worker().deliver(key), "identity_review")
        row = self.journal.entry(uid)
        self.assertEqual(row["state"], "identity_review")
        self.assertEqual(row["resolver"], "ehr")
        self.assertEqual(row["review_id"], self.peer.holds[uid]["review"])
        self.assertEqual(self.db.execute("SELECT link_id FROM ehr_patient_link_hold").fetchall(), [(uid,)])
        sent = json.loads(self.journal.cipher.decrypt(self._jobs()[0][3].encode()))
        sent["message_id"] = str(uuid4())
        sent["payload"]["demographic_version"] += 1
        with self.journal.transaction():
            self.journal.enqueue(sent)
        self.assertEqual(self._worker().deliver(sent["message_id"]), "skipped")
        self.assertEqual(self._worker().drain(limit=1), [])
        self.assertEqual(len(self.peer.updates), 1)

    def _decision(self, outcome="confirm"):
        uid, key = self._pending_update()
        self.peer.applied[uid]["birth_date"] = "1990-04-06"
        self.assertEqual(self._worker().deliver(key), "identity_review")
        sent = self.peer.updates[-1]
        notice = self.peer.decide(self.peer.compare(uid), outcome)
        self.snapshot = sent["payload"]["snapshot"]
        self.version = sent["payload"]["demographic_version"]
        return uid, notice

    def _receive_review(self, notice, *, access=None):
        from open_practice.registry.ehr_hold_store import SiteReviews

        # Exercise the same decision and SQL journal. site_ehr_link tests
        # the Frappe connection, staff grants and real projection separately.
        with patch.object(ehr_staff, "current_projection", return_value=(self.snapshot, self.version)):
            worker = self._worker()
            with worker.store.transaction():
                return SiteReviews(worker)._receive_locked(notice, access or self.peer.access("patient-1"))

    def test_native_initial_identity_review_catches_up_without_a_delivery_hold(self):
        from ehr_publication_fixture import PublicationChart

        self.peer = self.trial.chart = PublicationChart(self.route.ehr_issuer, self.trial.schema)
        self.peer.patients["OC-1"]["birth_date"] = None
        self.open_site()
        receipt = self.service.confirm(self.compare())
        uid = receipt["link_id"]
        self.assertEqual(receipt["status"], "identity_review")
        self.assertFalse(self.db.execute("SELECT 1 FROM ehr_patient_link_hold").fetchone())
        notice = self.peer.resolve(uid, "confirmed")
        self.version = notice["payload"]["applied_version"] + 1
        self.snapshot = dict(self.peer.applied[uid], preferred_name="Synthetic Since Link")
        ack = self._receive_review(notice)
        self.assertEqual(self._receive_review(notice), ack)
        self.assertEqual(self._worker().drain(limit=2), ["applied"])
        self.assertEqual(self.peer.applied[uid], self.snapshot)
        self.assertEqual(self.peer.updates[-1]["payload"]["changed_fields"], ["preferred_name"])

    def test_native_public_review_entry_uses_the_site_boundary(self):
        uid, notice = self._decision("reject")

        with patch.object(ehr_staff, "review_transaction", side_effect=EhrRefusal) as native:
            with self.assertRaises(EhrRefusal):
                self._worker().reviews.receive(notice, access=self.peer.access("patient-1"))
        native.assert_called_once()
        self.assertFalse(self.journal.entry(uid).get("rejection"))

    def test_native_revoked_resolution_suppresses_subsequent_confirmation(self):
        uid, notice = self._decision()
        terminal = self.peer._send(uid, "link.review_resolved", dict(
            review_id=notice["payload"]["review_id"], resolved_by="reviewer", outcome="revoked"))
        ack = self._receive_review(terminal)
        self.assertEqual(self._receive_review(terminal), ack)
        self.assertEqual(self.journal.receipt(uid)["status"], "revoked")
        self.assertEqual(self._receive_review(notice)["payload"]["reject_reason"], "link_revoked")
        self.assertFalse(self.db.execute("SELECT 1 FROM ehr_patient_link_hold").fetchall())

    def test_native_resolution_activates_only_the_compared_version_and_replays_receipt(self):
        uid, notice = self._decision()
        ack = self._receive_review(notice)
        self.assertEqual(ack["payload"]["result"], "received")
        self.open_site()
        self.assertEqual(self._receive_review(notice), ack)
        self.assertEqual(self.journal.receipt(uid)["status"], "active")
        self.assertEqual(len(self._jobs()), 1)
        with self.assertRaises(EhrRefusal):
            self._receive_review(dict(notice, message_id=str(uuid4())))
        with self.assertRaises(EhrRefusal):
            self._receive_review(dict(notice, payload=dict(notice["payload"], resolved_by="another")))
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM ehr_patient_review_receipt").fetchone(), (1,))

    def test_native_resolution_refuses_wrong_sender_scope_review_link_or_version(self):
        uid, notice = self._decision()
        for key, value in [("issuer", "wrong-chart"), ("link_id", str(uuid4())),
                           ("subject", dict(notice["subject"], ehr_patient=dict(
                               notice["subject"]["ehr_patient"], value="OC-OTHER"))),
                           ("payload", dict(notice["payload"], applied_version=self.version + 1)),
                           ("payload", dict(notice["payload"], review_id=str(uuid4())))]:
            with self.subTest(key=key), self.assertRaises(EhrRefusal):
                self._receive_review(dict(notice, **{key: value}))
        for change in (dict(subject="other"), dict(role="staff"), dict(route=replace(self.route, office_id="other"))):
            with self.assertRaises(EhrRefusal):
                self._receive_review(notice, access=replace(self.peer.access("patient-1"), **change))
        self.assertEqual(self.journal.receipt(uid)["status"], "identity_review")
        self.assertFalse(self.db.execute("SELECT 1 FROM ehr_patient_review_receipt").fetchall())

    def test_native_resolution_refuses_different_snapshot_at_same_ordinal(self):
        uid, notice = self._decision()
        self.snapshot = dict(self.snapshot, preferred_name="Synthetic Different")
        with self.assertRaises(EhrRefusal):
            self._receive_review(notice)
        self.assertEqual(self.journal.receipt(uid)["status"], "identity_review")
        self.assertEqual(len(self._jobs()), 1)

    def test_native_resolution_without_version_republishes_identical_snapshot_once(self):
        uid, notice = self._decision()
        del notice["payload"]["applied_version"]
        ack = self._receive_review(notice)
        self.assertEqual(self._receive_review(notice), ack)
        first, second = self._jobs()
        self.assertEqual(first[2], second[2])
        self.assertNotEqual(first[0], second[0])
        self.assertEqual(self._worker().drain(limit=4), ["duplicate"])
        self.assertEqual(self.peer.updates[-1]["payload"]["provenance"]["reason"], "republish_after_review")
        self.assertEqual(self.journal.receipt(uid)["status"], "active")

    def test_native_resolution_newer_birth_date_reopens_a_different_review(self):
        uid, notice = self._decision()
        self.version += 1
        self.snapshot = dict(self.snapshot, birth_date="1990-04-09")
        ack = self._receive_review(notice)
        self.assertEqual(self._worker().drain(limit=3), ["identity_review"])
        self.assertEqual(self._receive_review(notice), ack)
        self.assertEqual(self.peer.updates[-1]["payload"]["changed_fields"], ["birth_date"])
        self.assertNotEqual(self.journal.entry(uid)["review_id"], notice["payload"]["review_id"])
        self.assertEqual(self.peer.versions[uid], self.version - 1)

    def test_native_rejected_hold_stays_closed_to_confirmation_and_foreign_versions(self):
        uid, notice = self._decision("reject")
        with self.assertRaises(EhrRefusal):
            self._receive_review(dict(notice, payload=dict(notice["payload"], held_versions=[self.version + 1])))
        ack = self._receive_review(notice)
        self.assertEqual(self._receive_review(notice), ack)
        work = self.journal.entry(uid)["rejection"]
        self.assertEqual(work, dict(owner="registrar-1", versions=[self.version]))
        late = self.peer._send(uid, "link.review_resolved", dict(
            review_id=notice["payload"]["review_id"], outcome="confirmed", resolved_by="reviewer"))
        with self.assertRaises(EhrRefusal):
            self._receive_review(late)
        self.assertEqual(self.journal.receipt(uid)["status"], "identity_review")
        self.assertEqual(self._worker().drain(limit=2), [])

    def test_native_resolution_failure_after_enqueue_rolls_back_state_and_reservation(self):
        from open_practice.registry.ehr_hold_store import ReviewJournal

        uid, notice = self._decision()
        self.version += 1
        self.snapshot = dict(self.snapshot, preferred_name="Synthetic Updated")
        with patch.object(ReviewJournal, "remember_review", side_effect=RuntimeError), self.assertRaises(RuntimeError):
            self._receive_review(notice)
        self.assertEqual(self.journal.receipt(uid)["status"], "identity_review")
        self.assertEqual(len(self._jobs()), 1)
        self.assertEqual(self.db.execute("SELECT link_id FROM ehr_patient_link_hold").fetchall(), [(uid,)])
        self.assertEqual(self._receive_review(notice)["payload"]["result"], "received")
        self.assertEqual(self._worker().drain(limit=2), ["applied"])

    def test_native_resolution_loses_to_revocation_before_dispatch_and_replay(self):
        uid, notice = self._decision()
        self.version += 1
        self.snapshot = dict(self.snapshot, preferred_name="Synthetic Updated")
        self._receive_review(notice)
        self._revoke_delivery(uid)
        self.assertEqual(self._receive_review(notice)["payload"]["reject_reason"], "link_revoked")
        self.assertEqual(self._worker().drain(limit=2), ["skipped"])
        self.assertEqual(self._job_state(self._jobs()[-1][0])[0], "suppressed")
        self.assertEqual(len(self.peer.updates), 1)

    def test_native_resolution_missing_reservation_fails_closed(self):
        uid, notice = self._decision()
        self.db.execute("DELETE FROM ehr_patient_link_hold WHERE link_id=?", (uid,))
        self.db.commit()
        with self.assertRaises(EhrRefusal):
            self._receive_review(notice)
        self.assertEqual(self.journal.receipt(uid)["status"], "identity_review")

    def test_native_resolution_earlier_comparison_republishes_unseen_inflight_version(self):
        uid, key = self._pending_update()
        self.peer.applied[uid]["birth_date"] = "1990-04-06"
        worker = self._worker()
        first, _, _ = worker._reserve(key)
        answer = self.peer.publish(first)
        compared = self.peer.compare(uid)
        self.version = first["payload"]["demographic_version"] + 1
        self.snapshot = dict(first["payload"]["snapshot"], preferred_name="Synthetic Unseen",
                             confidential_communication=dict(restrictions=["no_email"]))
        later = dict(first, message_id=str(uuid4()), payload=dict(
            first["payload"], demographic_version=self.version, snapshot=self.snapshot))
        with self.journal.transaction():
            self.journal.enqueue(later)
        second, _, _ = worker._reserve(later["message_id"])
        following = self.peer.publish(second)
        access = self.peer.access("patient-1")
        for ack in (answer, following):
            with worker.store.transaction():
                worker.store._lock()
                worker.store.record_dispatch(first if ack is answer else second)
            worker.acknowledge(ack, access=access)
        self._receive_review(self.peer.decide(compared, "confirm"))
        self.assertEqual(self.peer.versions[uid], self.version - 1)
        self.assertEqual(self._worker().drain(limit=4), ["applied"])
        self.assertEqual(self.peer.applied[uid], self.snapshot)
        self.assertEqual(len(self._jobs()), 3)

    def test_office_cannot_reuse_the_same_key_on_another_site(self):
        uid = self.service.confirm(self.compare())["link_id"]
        self.site.local.site = self.cfg["local_site"] = "other.example"
        self.open_site()
        with self.assertRaises(EhrRefusal):
            self.journal.entry(uid)
        with self.assertRaises(EhrRefusal):
            self.compare()
