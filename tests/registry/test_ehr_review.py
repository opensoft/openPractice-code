"""EB-05. Two independent stores, authenticated contract messages, synthetic patients only."""

from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from dataclasses import replace
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier
from unittest import TestCase, skipUnless
from unittest.mock import patch
from uuid import uuid4

from open_practice.ehr_contract import EhrRefusal
from open_practice.registry.context import RegistryAccessDenied
from open_practice.registry.ehr_review import LinkReviews, REVIEW_CAPABILITY
from open_practice.registry.transport import ApiFault
from ehr_link_fixture import LinkedVisit, LinkJournal, LinkTrial
from ehr_review_fixture import ReviewChart


SCHEMA = os.getenv("RATIFIED_PATIENT_LINK_SCHEMA")


@skipUnless(SCHEMA, "requires the ratified patient-link schema")
class LinkReviewTests(TestCase):
    def setUp(self):
        folder = self.enterContext(TemporaryDirectory())
        self.trial = LinkTrial(Path(folder), SCHEMA)
        self.addCleanup(self.trial.close)
        self.trial.grant = replace(
            self.trial.grant, capabilities=self.trial.grant.capabilities | {REVIEW_CAPABILITY},
        )
        self.trial.patients["patient-2"] = {**self.trial.patients["patient-1"], "patient_id": "patient-2"}
        self.chart = self.trial.chart = ReviewChart("chart-test", SCHEMA)
        self.reviews = LinkReviews(self.trial.service())

    def link(self, patient="patient-1", target="OC-1"):
        service = self.trial.service()
        view = service.preview({"patient_id": patient, "ehr_patient_id": target, "mode": "link_existing"})
        result = service.confirm({"comparison": view["comparison"], "confirmed": True})
        return self.trial.links.entry(result["link_id"])

    def mismatch(self):
        self.chart.patients["OC-1"]["name"] = "Other Synthetic"
        row = self.link()
        self.assertEqual((row["state"], row["resolver"]), ("identity_review", "ehr"))
        return row

    def local_conflict(self):
        first = self.link()
        # A restored peer has lost its cross-reference. The registry still has it.
        self.chart = self.trial.chart = ReviewChart("chart-test", SCHEMA)
        self.reviews = LinkReviews(self.trial.service())
        return first, self.link("patient-2")

    def deliver(self, message):
        patient = message["subject"]["openpractice_patient"]["value"]
        return self.reviews.receive(message, access=self.chart.access(patient))

    def restart(self):
        self.trial.reopen()
        self.reviews = LinkReviews(self.trial.service())

    def decide(self, row, outcome):
        return self.reviews.resolve({
            "link_id": row["link_id"], "review_id": row["review_id"], "outcome": outcome,
        })

    def revoke(self, row):
        return self.reviews.revoke({"link_id": row["link_id"], "reason": "wrong_patient"})

    def status(self, row):
        return self.trial.links.receipt(row["link_id"])["status"]

    def test_ehr_owns_duplicate_target_and_neither_side_can_confirm_it(self):
        first, duplicate = self.link(), self.link("patient-2")
        self.assertEqual(duplicate["reason"], "second_active_link_same_issuer")
        before = deepcopy(self.trial.patients), deepcopy(self.chart.patients)
        for outcome in ("confirmed", "revoked"):
            with self.assertRaises(EhrRefusal):
                self.decide(duplicate, outcome)
        with self.assertRaises(EhrRefusal):
            self.chart.resolve(duplicate["link_id"], "confirmed")
        forged = self.chart.decision(duplicate["link_id"], "confirmed")
        with self.assertRaises(EhrRefusal):
            self.deliver(forged)
        self.assertEqual(self.status(duplicate), "identity_review")
        notice = self.chart.resolve(duplicate["link_id"], "revoked")
        self.assertEqual(self.deliver(notice)["payload"]["result"], "received")
        self.assertEqual(self.status(duplicate), "revoked")
        self.assertEqual(self.status(first), "active")
        self.assertEqual(before, (self.trial.patients, self.chart.patients))
        self.assertEqual(len(self.trial.links.events()), 1)

    def test_registry_owns_mirror_and_a_lost_ack_replays_identical_resolution(self):
        first, duplicate = self.local_conflict()
        self.assertEqual((duplicate["resolver"], duplicate["state"]), ("openpractice", "identity_review"))
        with self.assertRaises(EhrRefusal):
            self.decide(duplicate, "confirmed")
        for outcome in ("confirmed", "revoked"):
            spoof = self.chart.decision(duplicate["link_id"], outcome, review_id=duplicate["review_id"])
            with self.assertRaises(EhrRefusal):
                self.deliver(spoof)
        self.assertEqual(self.trial.links.events(), [])
        before = deepcopy(self.trial.patients), deepcopy(self.chart.patients)
        receipt = self.decide(duplicate, "revoked")
        notice = self.reviews.outgoing(receipt["message_id"])
        self.assertEqual(notice["message_type"], "link.review_resolved")
        self.assertEqual(notice["payload"]["resolved_by"], self.trial.grant.roster_id)
        ack = self.chart.accept(notice)
        self.restart()
        self.assertEqual(self.reviews.outgoing(receipt["message_id"]), notice)
        self.assertEqual(self.chart.accept(notice), ack)
        self.reviews.acknowledge(ack, access=self.chart.access("patient-2"))
        self.assertIsNone(self.reviews.outgoing(receipt["message_id"]))
        self.assertEqual(self.status(first), "active")
        self.assertEqual(self.status(duplicate), "revoked")
        self.assertEqual(before, (self.trial.patients, self.chart.patients))
        event, = self.trial.links.events()
        self.assertEqual(event["reason"], "second_active_link_same_issuer")
        self.assertTrue(event["recorded_at"])
        self.assertNotIn("Example", str(event))
        self.assertNotIn("patient-2", str(event))

    def test_review_blocks_clinical_access_and_updates_until_current_resolver_confirms(self):
        row = self.mismatch()
        key = row["link_id"]
        visit = LinkedVisit(self.trial, key)
        self.assertIsNone(visit.active_billing_session())
        self.assertEqual(self.chart.try_update(key), "identity_review")
        before = deepcopy(self.trial.patients), deepcopy(self.chart.patients)
        notice = self.chart.resolve(key, "confirmed")
        self.assertIsNone(visit.active_billing_session())
        ack = self.deliver(notice)
        self.assertEqual(ack["payload"], {"acked_message_id": notice["message_id"], "result": "received"})
        self.assertEqual(self.status(row), "active")
        self.assertEqual(visit.active_billing_session().link.link_id, key)
        self.restart()
        self.assertEqual(self.deliver(notice), ack)
        self.assertEqual(len(self.trial.links.events()), 1)
        self.assertEqual(before, (self.trial.patients, self.chart.patients))
        with self.assertRaises(EhrRefusal):
            self.deliver({**notice, "message_id": str(uuid4())})
        self.assertEqual(self.status(row), "active")

    def test_in_flight_confirmation_loses_to_registry_revocation_on_both_sides(self):
        row = self.mismatch()
        key = row["link_id"]
        before = deepcopy(self.trial.patients), deepcopy(self.chart.patients)
        flying = self.chart.resolve(key, "confirmed")
        outbound = self.revoke(row)
        self.restart()
        late = self.deliver(flying)
        self.assertEqual(late["payload"]["reject_reason"], "link_revoked")
        notice = self.reviews.outgoing(outbound["message_id"])
        self.assertEqual(notice["message_type"], "link.revoked")
        ack = self.chart.accept(notice)
        self.reviews.acknowledge(ack, access=self.chart.access("patient-1"))
        self.assertEqual(self.chart.status(key), "revoked")
        self.assertIsNone(self.chart.dispatch(flying))
        self.assertEqual(self.status(row), "revoked")
        self.assertEqual(self.deliver(flying)["payload"]["result"], "rejected")
        self.assertIsNone(LinkedVisit(self.trial, key).active_billing_session())
        self.assertEqual(before, (self.trial.patients, self.chart.patients))
        self.assertEqual(len(self.trial.links.events()), 1)

    def test_revocation_after_an_accepted_confirmation_survives_replay_and_restart(self):
        row = self.mismatch()
        message = self.chart.resolve(row["link_id"], "confirmed")
        self.deliver(message)
        revoke = self.chart.revoke(row["link_id"])
        ack = self.deliver(revoke)
        self.restart()
        self.assertEqual(self.deliver(revoke), ack)
        self.assertEqual(self.deliver(message)["payload"]["reject_reason"], "link_revoked")
        self.assertEqual(self.status(row), "revoked")
        self.assertEqual([event["state"] for event in self.trial.links.events()], ["active", "revoked"])
        self.assertIsNone(LinkedVisit(self.trial, row["link_id"]).active_billing_session())

    def test_review_id_and_subject_and_resolver_must_match_the_active_decision(self):
        row = self.mismatch()
        decision = self.chart.resolve(row["link_id"], "confirmed")
        for path, replacement in (
            (("issuer",), "another-chart"), (("link_id",), str(uuid4())),
            (("subject", "openpractice_patient", "value"), "patient-2"),
            (("subject", "ehr_patient", "issuer"), "another-chart"),
            (("subject", "ehr_patient", "value"), "OC-2"),
            (("payload", "review_id"), str(uuid4())), (("payload", "applied_version"), 3),
            (("payload", "extra"), "should-never-persist"),
            (("contract_version",), "2.0"), (("message_type",), "link.request"),
        ):
            message = deepcopy(decision)
            node = message
            for part in path[:-1]:
                node = node[part]
            node[path[-1]] = replacement
            with self.subTest(path=path), self.assertRaises(EhrRefusal) as err:
                self.deliver(message)
            self.assertNotIn("should-never-persist", str(err.exception))
        self.assertEqual(self.status(row), "identity_review")
        self.assertEqual(self.trial.links.events(), [])
        self.assertFalse(self.trial.links.db.execute("SELECT 1 FROM received").fetchone())

    def test_peer_admission_and_scope_are_checked_at_receipt_and_commit(self):
        row = self.mismatch()
        message = self.chart.resolve(row["link_id"], "confirmed")
        channel = self.chart.access("patient-1")
        for change in ({"subject": "patient-2"}, {"role": "admin"}, {"purpose": "billing"},
                       {"route": replace(channel.route, office_id="other")}, {"digest": "0" * 64}):
            with self.subTest(change=change), self.assertRaises(EhrRefusal):
                self.reviews.receive(message, access=replace(channel, **change))
        with patch.object(self.chart, "access", side_effect=[channel, replace(channel, role="expired")]):
            with self.assertRaises(EhrRefusal):
                self.reviews.receive(message, access=channel)
        self.assertEqual(self.status(row), "identity_review")
        self.assertEqual(self.trial.links.events(), [])

    def test_local_reviewer_must_be_current_scoped_and_separate_from_link_permission(self):
        _, row = self.local_conflict()
        original = self.trial.grant
        for change in (
            {"capabilities": original.capabilities - {REVIEW_CAPABILITY}},
            {"actor_kind": "agent"}, {"active": False}, {"office_ids": frozenset({"other"})},
        ):
            self.trial.grant = replace(original, **change)
            with self.subTest(change=change), self.assertRaises(RegistryAccessDenied):
                self.decide(row, "revoked")
        self.trial.grant = original
        with self.assertRaises(EhrRefusal):
            self.decide({**row, "review_id": str(uuid4())}, "revoked")
        with self.assertRaises(ApiFault):
            self.reviews.revoke({"link_id": row["link_id"], "reason": "wrong_patient", "revoked_by": "injected"})
        with self.assertRaises(EhrRefusal):
            self.reviews.revoke({"link_id": row["link_id"], "reason": "free text"})
        with patch.dict(self.trial.patients["patient-2"], office_id="other"), self.assertRaises(RegistryAccessDenied):
            self.decide(row, "revoked")
        session = [(self.trial.user, original), (self.trial.user, replace(original, roster_id="other"))]
        with patch.object(self.reviews.links, "session", side_effect=session), self.assertRaises(RegistryAccessDenied):
            self.decide(row, "revoked")
        self.assertEqual(self.status(row), "identity_review")
        self.assertEqual(self.trial.links.events(), [])

    def test_offline_revocation_is_committed_with_delivery_or_rolled_back_together(self):
        row = self.link()
        with patch.object(self.trial.links, "enqueue", side_effect=RuntimeError), self.assertRaises(RuntimeError):
            self.revoke(row)
        self.assertEqual(self.status(row), "active")
        self.assertEqual(self.trial.links.events(), [])
        with patch.object(self.chart, "access", side_effect=TimeoutError):
            decision = self.revoke(row)
            with self.assertRaises(TimeoutError):
                self.reviews.outgoing(decision["message_id"])
        self.assertEqual(self.status(row), "revoked")
        self.assertIsNone(LinkedVisit(self.trial, row["link_id"]).active_billing_session())
        self.restart()
        self.assertEqual(self.reviews.outgoing(decision["message_id"])["payload"]["reason"], "wrong_patient")

    def test_bad_ack_cannot_clear_a_different_pending_revocation(self):
        row = self.link()
        key = self.revoke(row)["message_id"]
        sent = self.reviews.outgoing(key)
        ack = self.chart.accept(sent)
        for change in (
            {"correlation_id": str(uuid4())}, {"link_id": str(uuid4())},
            {"issuer": "different-site"}, {"message_id": key},
            {"payload": {**ack["payload"], "acked_message_id": str(uuid4())}},
            {"payload": {**ack["payload"], "reject_reason": "link_unknown"}},
        ):
            with self.subTest(change=change), self.assertRaises(EhrRefusal):
                self.reviews.acknowledge({**ack, **change}, access=self.chart.access("patient-1"))
            self.assertEqual(self.reviews.outgoing(key), sent)
        self.reviews.acknowledge(ack, access=self.chart.access("patient-1"))
        self.assertIsNone(self.reviews.outgoing(key))

    def test_response_loss_never_applies_a_decision_twice_or_accepts_a_reused_id_with_new_content(self):
        row = self.mismatch()
        message = self.chart.resolve(row["link_id"], "confirmed")
        with patch.object(self.trial.links, "remember", side_effect=RuntimeError), self.assertRaises(RuntimeError):
            self.deliver(message)
        self.assertEqual(self.status(row), "identity_review")
        self.assertEqual(self.trial.links.events(), [])
        ack = self.deliver(message)
        changed = deepcopy(message)
        changed["payload"]["resolved_by"] = "different-signer"
        with self.assertRaisesRegex(EhrRefusal, "version_content_conflict"):
            self.deliver(changed)
        self.assertEqual(self.deliver(message), ack)
        self.assertEqual(len(self.trial.links.events()), 1)

    def test_revocation_disables_a_queued_local_confirmation_before_dispatch(self):
        first = self.link()
        self.chart = self.trial.chart = ReviewChart("chart-test", SCHEMA)
        self.chart.patients["OC-2"] = {**self.chart.patients["OC-1"], "id": "OC-2"}
        self.reviews = LinkReviews(self.trial.service())
        row = self.link(target="OC-2")
        self.assertEqual(row["reason"], "issuer_value_active_elsewhere")
        with self.assertRaises(EhrRefusal):
            self.decide(row, "confirmed")
        self.revoke(first)
        sent = self.decide(row, "confirmed")
        self.revoke(row)
        self.restart()
        self.assertIsNone(self.reviews.outgoing(sent["message_id"]))
        self.assertEqual(self.status(row), "revoked")

    def test_competing_target_never_becomes_confirmable_when_the_first_link_ends(self):
        first, row = self.local_conflict()
        self.revoke(first)
        with self.assertRaises(EhrRefusal):
            self.decide(row, "confirmed")
        self.assertEqual(self.status(row), "identity_review")

    def test_a_claim_on_both_active_references_uses_the_nonconfirmable_reason(self):
        self.chart.patients["OC-2"] = {**self.chart.patients["OC-1"], "id": "OC-2"}
        self.link()
        self.link("patient-2", "OC-2")
        row = self.link("patient-1", "OC-2")
        self.assertEqual(row["reason"], "second_active_link_same_issuer")
        with self.assertRaises(EhrRefusal):
            self.deliver(self.chart.decision(row["link_id"], "confirmed"))

    def test_ack_message_id_cannot_be_reused_to_clear_another_notice(self):
        self.chart.patients["OC-2"] = {**self.chart.patients["OC-1"], "id": "OC-2"}
        one, two = self.link(), self.link("patient-2", "OC-2")
        a, b = (self.revoke(row)["message_id"] for row in (one, two))
        first, second = (self.chart.accept(self.reviews.outgoing(key)) for key in (a, b))
        self.reviews.acknowledge(first, access=self.chart.access("patient-1"))
        self.restart()
        altered = {**second, "message_id": first["message_id"]}
        with self.assertRaisesRegex(EhrRefusal, "version_content_conflict"):
            self.reviews.acknowledge(altered, access=self.chart.access("patient-2"))
        self.assertIsNotNone(self.reviews.outgoing(b))
        self.reviews.acknowledge(second, access=self.chart.access("patient-2"))
        self.assertIsNone(self.reviews.outgoing(b))

    def test_delayed_confirmations_cannot_attach_to_a_new_conflict(self):
        row = self.mismatch()
        notice = self.chart.resolve(row["link_id"], "confirmed")
        # A different reference took the target before delivery.
        self.trial.chart = ReviewChart("chart-test", SCHEMA)
        competing = self.link("patient-2")
        self.assertEqual(competing["state"], "active")
        with self.assertRaises(EhrRefusal):
            self.deliver(notice)
        self.assertEqual(self.status(row), "identity_review")
        self.assertEqual(self.status(competing), "active")

    def test_held_update_requires_known_dispatch_and_blocks_the_link_until_revoked(self):
        row = self.link()
        key = row["link_id"]
        visit = LinkedVisit(self.trial, key)
        sent, held = self.chart.hold(key)
        access = self.chart.access(row["patient"])
        with self.assertRaises(EhrRefusal):
            self.reviews.record_hold(held, access=access)
        self.trial.links.record_dispatch(sent)
        changed = deepcopy(held)
        changed["payload"]["demographic_version"] += 1
        with self.assertRaises(EhrRefusal):
            self.reviews.record_hold(changed, access=access)
        self.assertEqual(self.status(row), "active")
        self.reviews.record_hold(held, access=access)
        self.restart()
        self.reviews.record_hold(held, access=access)
        review = self.trial.links.entry(key)
        self.assertEqual(review["state"], "identity_review")
        self.assertEqual(review["review_id"], held["payload"]["review_id"])
        self.assertEqual(review["resolver"], "ehr")
        self.assertIsNone(visit.active_billing_session())
        self.assertEqual(self.chart.try_update(key), "identity_review")
        self.assertNotIn(key, self.chart.applied)
        with self.assertRaises(EhrRefusal):
            self.decide(review, "confirmed")
        notice = self.revoke(review)
        self.chart.accept(self.reviews.outgoing(notice["message_id"]))
        self.reviews.record_hold(held, access=access)
        self.assertEqual(self.status(row), "revoked")
        self.assertEqual(self.chart.status(key), "revoked")
        self.assertEqual(len(self.trial.links.events()), 2)

    def test_concurrent_registry_revocation_and_ehr_confirmation_use_independent_connections(self):
        row = self.mismatch()
        key = row["link_id"]
        confirmation = self.chart.resolve(key, "confirmed")
        start = Barrier(2, timeout=8)

        def change(revoke):
            journal = LinkJournal(self.trial.path)
            try:
                links = self.trial.service()
                links.journal = journal
                reviews = LinkReviews(links)
                start.wait()
                if revoke:
                    return reviews.revoke({"link_id": key, "reason": "wrong_patient"})
                return reviews.receive(confirmation, access=self.chart.access("patient-1"))
            finally:
                journal.db.close()

        with ThreadPoolExecutor(max_workers=2) as pool:
            revoked, received = pool.map(change, (True, False))
        self.assertIn(received["payload"]["result"], ("received", "rejected"))
        self.restart()
        self.assertEqual(self.status(row), "revoked")
        self.assertEqual(self.trial.links.events()[-1]["state"], "revoked")
        self.chart.accept(self.reviews.outgoing(revoked["message_id"]))
        self.assertEqual(self.chart.status(key), "revoked")
        self.assertEqual(self.deliver(confirmation)["payload"]["reject_reason"], "link_revoked")
        self.assertIsNone(LinkedVisit(self.trial, key).active_billing_session())

    def test_disabling_reviewer_during_the_last_patient_read_prevents_commit(self):
        _, row = self.local_conflict()
        fetch = self.reviews.links.patient

        def revoke_access(*args):
            patient = fetch(*args)
            self.trial.grant = replace(self.trial.grant, active=False)
            return patient

        with patch.object(self.reviews.links, "patient", revoke_access), self.assertRaises(RegistryAccessDenied):
            self.decide(row, "revoked")
        self.assertEqual(self.status(row), "identity_review")
        self.assertFalse(self.trial.links.events())

    def test_superseded_link_does_not_resume_or_emit_a_confirmation(self):
        row = self.mismatch()
        key = row["link_id"]
        decision = self.chart.resolve(key, "confirmed")
        self.trial.links.db.execute("UPDATE links SET state='superseded' WHERE link_id=?", (key,))
        self.assertEqual(self.deliver(decision)["payload"]["reject_reason"], "link_superseded")
        self.assertEqual(self.status(row), "superseded")
        self.assertEqual(self.trial.links.events(), [])

    def test_an_unsent_notice_cannot_be_acknowledged(self):
        row = self.link()
        message_id = self.revoke(row)["message_id"]
        ack = self.chart._send(row["link_id"], "message.ack",
                               {"acked_message_id": message_id, "result": "received"}, correlation_id=message_id)
        with self.assertRaises(EhrRefusal):
            self.reviews.acknowledge(ack, access=self.chart.access("patient-1"))
        self.assertEqual(self.reviews.outgoing(message_id)["message_id"], message_id)

    def test_chart_revocation_crossing_registry_confirmation_never_reactivates_the_link(self):
        first = self.link()
        self.chart = self.trial.chart = ReviewChart("chart-test", SCHEMA)
        self.chart.patients["OC-2"] = {**self.chart.patients["OC-1"], "id": "OC-2"}
        self.reviews = LinkReviews(self.trial.service())
        row = self.link(target="OC-2")
        self.revoke(first)
        key = self.decide(row, "confirmed")["message_id"]
        in_flight = self.reviews.outgoing(key)
        self.deliver(self.chart.revoke(row["link_id"]))
        with self.assertRaisesRegex(EhrRefusal, "link_revoked"):
            self.chart.accept(in_flight)
        self.restart()
        self.assertIsNone(self.reviews.outgoing(key))
        self.assertEqual(self.status(row), "revoked")
        self.assertEqual(self.chart.status(row["link_id"]), "revoked")
