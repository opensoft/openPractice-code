"""EB-08. Exercise the real publication and receipt paths against independent synthetic stores."""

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
from ehr_link_fixture import LinkedVisit
from ehr_publication_fixture import PublicationChart, PublicationJournal, PublicationTrial


SCHEMA = os.getenv("RATIFIED_PATIENT_LINK_SCHEMA")


@skipUnless(SCHEMA, "requires the pinned patient link contract")
class ResumptionTests(TestCase):
    def setUp(self):
        temp = self.enterContext(TemporaryDirectory())
        self.trial = PublicationTrial(Path(temp), SCHEMA)
        self.addCleanup(self.trial.close)
        self.enterContext(self.trial.registry())
        self.chart = self.trial.chart
        self.key = self.trial.link(self.chart)
        self.access = self.chart.access("patient-1")
        self.pub = self.trial.publisher()

    def restart(self):
        self.trial.reopen()
        self.pub = self.trial.publisher()

    def receive(self, message):
        return self.pub.reviews.receive(message, access=self.access)

    def hold(self):
        self.trial.edit({"birth_date": "1990-04-08"})
        self.assertEqual(self.trial.deliver_last(), "identity_review")
        return self.chart.compare(self.key)

    def rejected(self):
        ticket = self.hold()
        notice = self.chart.decide(ticket, "reject")
        self.assertEqual(self.receive(notice)["payload"]["result"], "received")
        return notice

    def request(self):
        alert, = self.pub.patient_alerts("patient-1")
        self.assertEqual(alert["result"], "hold_rejected")
        self.assertEqual(alert["owner"], "staff-followup")
        self.assertNotIn("1990-", str(alert))
        return {"practice_id": "practice", "patient_id": "patient-1", "link_id": alert["link_id"],
                "review_id": alert["review_id"], "demographic_version": alert["version"]}

    def test_confirm_three_republishes_four_once_and_a_second_birth_date_opens_new_review(self):
        self.trial.edit({"preferred_name": "Synthetic First"})
        self.assertEqual(self.trial.deliver_last(), "applied")
        ticket = self.hold()
        self.trial.edit({"birth_date": "1990-04-09"})
        self.assertEqual(self.pub.drain(limit=3), [])
        notice = self.chart.decide(ticket, "confirm")
        self.assertEqual(notice["payload"]["applied_version"], 3)
        self.assertEqual(self.chart.applied[self.key]["birth_date"], "1990-04-08")
        self.assertIsNone(LinkedVisit(self.trial, self.key).active_billing_session())
        receipt = self.receive(notice)
        self.restart()
        self.assertEqual(self.receive(notice), receipt)
        self.assertEqual(len(self.trial.links.queue()), 3)
        self.assertEqual(self.pub.drain(limit=2), ["identity_review"])
        update = self.chart.updates[-1]["payload"]
        self.assertEqual(update["demographic_version"], 4)
        self.assertEqual(update["provenance"]["reason"], "republish_after_review")
        self.assertEqual(update["changed_fields"], ["birth_date"])
        self.assertTrue(update["identity_significant"])
        self.assertEqual(update["snapshot"]["birth_date"], "1990-04-09")
        self.assertEqual(self.chart.applied[self.key]["birth_date"], "1990-04-08")
        self.assertNotEqual(self.chart.holds[self.key]["review"], notice["payload"]["review_id"])
        self.assertEqual(self.receive(notice), receipt)
        self.assertEqual(self.pub.drain(limit=2), [])
        self.assertIsNone(self.trial.links.active(self.key))

    def two_in_flight(self, *, same_date=False):
        for version in range(2, 5):
            self.trial.edit({"preferred_name": f"Synthetic Version {version}"})
            self.assertEqual(self.trial.deliver_last(), "applied")
        self.trial.edit({"birth_date": "1990-04-08"})
        answers = []

        def delay(message):
            answers.append(PublicationChart.publish(self.chart, message))
            raise TimeoutError()

        with patch.object(self.chart, "publish", side_effect=delay):
            self.assertEqual(self.trial.deliver_last(), "pending")
            compared = self.chart.compare(self.key)

            def newer(patient):
                self.trial.directive(patient["party_id"], ["no_email"], {})
                self.trial.save({**patient, "preferred_name": "Synthetic Six",
                                 "birth_date": "1990-04-08" if same_date else "1990-04-09"})

            self.pub.edit("patient-1", "patient.update", newer)
            self.assertEqual(self.trial.deliver_last(), "pending")
        for reply in answers:
            self.assertEqual(self.pub.acknowledge(reply, access=self.access), "identity_review")
        self.assertEqual(self.chart.versions[self.key], 4)
        self.assertIsNone(self.chart.destination(self.key, "email"))
        return compared

    def test_compare_five_before_six_arrives_preserves_unseen_restrictions(self):
        ticket = self.two_in_flight()
        notice = self.chart.decide(ticket, "confirm")
        self.assertEqual(notice["payload"]["applied_version"], 5)
        self.assertEqual(self.chart.applied[self.key]["preferred_name"], "Synthetic Version 4")
        self.assertIsNone(self.chart.destination(self.key, "email"))
        self.receive(notice)
        self.assertEqual(self.pub.drain(limit=5), ["identity_review"])
        self.assertEqual(self.chart.versions[self.key], 5)
        self.assertIsNone(self.chart.destination(self.key, "email"))
        self.assertEqual(self.chart.compare(self.key)["version"], 6)

    def test_new_comparison_of_six_applies_six_without_republication(self):
        self.two_in_flight()
        notice = self.chart.decide(self.chart.compare(self.key), "confirm")
        self.receive(notice)
        self.assertEqual(self.chart.versions[self.key], 6)
        self.assertEqual(self.chart.applied[self.key]["preferred_name"], "Synthetic Six")
        self.assertIsNotNone(LinkedVisit(self.trial, self.key).active_billing_session())
        self.assertEqual(self.pub.patient_alerts("patient-1"), [])
        self.assertEqual(self.pub.drain(limit=5), [])

    def test_six_with_unchanged_held_birth_date_applies_only_by_republication(self):
        ticket = self.two_in_flight(same_date=True)
        self.receive(self.chart.decide(ticket, "confirm"))
        self.assertEqual(self.chart.versions[self.key], 5)
        self.assertEqual(self.pub.drain(limit=5), ["applied"])
        self.assertEqual(self.chart.applied[self.key]["preferred_name"], "Synthetic Six")

    def test_no_applied_version_republishes_same_version_under_a_new_id(self):
        ticket = self.hold()
        notice = self.chart.decide(ticket, "confirm")
        del notice["payload"]["applied_version"]
        receipt = self.receive(notice)
        self.restart()
        self.assertEqual(self.receive(notice), receipt)
        self.assertEqual(self.pub.drain(limit=3), ["duplicate"])
        old, new = self.chart.updates
        self.assertNotEqual(old["message_id"], new["message_id"])
        self.assertEqual(old["payload"]["snapshot"], new["payload"]["snapshot"])
        self.assertEqual(new["payload"]["provenance"]["reason"], "republish_after_review")
        self.assertEqual(self.pub.patient_alerts("patient-1"), [])

    def test_initial_review_also_catches_up_after_a_local_edit(self):
        other = PublicationChart("second-ehr", SCHEMA)
        other.patients["OC-1"]["name"] = "Synthetic Different Name"
        key = self.trial.link(other)
        self.trial.edit({"preferred_name": "Synthetic Since comparison"})
        pub = self.trial.publisher(other)
        notice = other.resolve(key, "confirmed")
        pub.reviews.receive(notice, access=other.access("patient-1"))
        self.assertEqual(pub.drain(limit=2), ["applied"])
        self.assertEqual(other.applied[key]["preferred_name"], "Synthetic Since comparison")
        self.assertEqual(other.updates[0]["payload"]["provenance"]["reason"], "republish_after_review")
        self.assertEqual(self.pub.drain(limit=2), ["applied"])

    def test_rejection_does_not_reactivate_on_confirmation_or_unrelated_edits(self):
        notice = self.rejected()
        receipt = self.receive(notice)
        self.restart()
        self.assertEqual(self.receive(notice), receipt)
        late = self.chart._send(self.key, "link.review_resolved", {
            "outcome": "confirmed", "review_id": notice["payload"]["review_id"],
            "applied_version": 2, "resolved_by": "reviewer",
        })
        with self.assertRaises(EhrRefusal):
            self.receive(late)
        self.trial.edit({"preferred_name": "Synthetic Changed"})
        self.trial.edit({"birth_date": "1990-04-08"})
        self.assertIsNone(self.trial.links.active(self.key))
        self.assertEqual(self.pub.drain(limit=10), [])
        self.assertEqual(self.request()["demographic_version"], 3)
        self.assertEqual(self.chart.applied[self.key]["birth_date"], "1990-04-07")

    def test_authorized_correction_publishes_only_latest_and_closes_staff_work(self):
        notice = self.rejected()
        self.trial.edit({"preferred_name": "Synthetic Updated"})
        self.trial.edit({"birth_date": "1990-04-07"})
        self.receive(notice)
        self.assertEqual(self.pub.drain(limit=5), ["applied"])
        self.assertEqual(self.chart.applied[self.key]["preferred_name"], "Synthetic Updated")
        self.assertEqual(self.chart.versions[self.key], 4)
        self.assertEqual(self.chart.updates[-1]["payload"]["provenance"]["reason"], "staff_correction")
        self.assertEqual(self.pub.patient_alerts("patient-1"), [])

    def test_reassertion_is_scoped_to_one_review_and_a_fresh_hold(self):
        old = self.rejected()
        request = self.request()
        self.pub.reviews.reassert(request)
        self.restart()
        with self.assertRaises(EhrRefusal):
            self.pub.reviews.reassert(request)
        self.assertEqual(self.pub.drain(limit=5), ["identity_review"])
        self.assertEqual(self.chart.updates[-1]["payload"]["provenance"], {
            "source": "staff", "reason": "reassertion_after_hold_rejected",
            "actor_ref": self.trial.grant.roster_id,
        })
        self.assertNotEqual(old["payload"]["review_id"], self.chart.holds[self.key]["review"])
        self.receive(old)
        self.assertEqual(self.pub.patient_alerts("patient-1")[0]["result"], "identity_review")
        self.assertEqual(len(self.trial.links.queue()), 2)

    def test_reassertion_requires_current_authority_version_and_subject(self):
        self.rejected()
        request = self.request()
        initial = self.trial.grant
        for permission in ("patient.update", REVIEW_CAPABILITY):
            self.trial.grant = replace(initial, capabilities=initial.capabilities - {permission})
            with self.assertRaises(RegistryAccessDenied):
                self.pub.reviews.reassert(request)
        self.trial.grant = initial
        for key in ("practice_id", "patient_id", "review_id", "link_id"):
            with self.assertRaises((EhrRefusal, RegistryAccessDenied, ApiFault)):
                self.pub.reviews.reassert({**request, key: str(uuid4())})
        with self.assertRaises(ApiFault):
            self.pub.reviews.reassert({**request, "birth_date": "1990-04-07"})
        self.trial.move("Synthetic Other Home")
        with self.assertRaises(ApiFault):
            self.pub.reviews.reassert(request)
        self.assertEqual(len(self.trial.links.queue()), 1)
        self.request()

    def test_false_version_subject_review_or_sender_cannot_resume(self):
        ticket = self.hold()
        self.trial.edit({"preferred_name": "Synthetic Never dispatched"})
        notice = self.chart.decide(ticket, "confirm")
        for key, bad in (("review_id", str(uuid4())), ("applied_version", 1),
                         ("applied_version", 3), ("applied_version", 2.0)):
            modified = deepcopy(notice)
            modified["payload"][key] = bad
            with self.assertRaises(EhrRefusal):
                self.receive(modified)
        for key in ("issuer", "link_id"):
            with self.assertRaises(EhrRefusal):
                self.receive({**notice, key: str(uuid4())})
        with self.assertRaises(EhrRefusal):
            self.pub.reviews.receive(notice, access=replace(self.access, subject="wrong"))
        with self.assertRaises(EhrRefusal):
            LinkReviews(self.trial.service()).receive(notice, access=self.access)
        self.assertIsNone(self.trial.links.active(self.key))
        self.assertEqual(len(self.trial.links.queue()), 1)
        self.receive(notice)

    def test_failure_between_decision_and_queue_rolls_back_both_and_receipt(self):
        ticket = self.hold()
        self.trial.move("Synthetic New address")
        notice = self.chart.decide(ticket, "confirm")
        with patch.object(self.trial.links, "enqueue_update", side_effect=OSError()):
            with self.assertRaises(OSError):
                self.receive(notice)
        self.restart()
        self.assertIsNone(self.trial.links.active(self.key))
        self.assertEqual(len(self.trial.links.events()), 1)
        self.receive(notice)
        self.assertEqual(self.pub.drain(limit=3), ["applied"])
        self.assertEqual(self.chart.applied[self.key]["address"][0]["lines"], ["Synthetic New address"])

    def test_rejection_must_name_exact_held_versions_for_this_review(self):
        self.two_in_flight()
        valid = self.chart.decide(self.chart.compare(self.key), "reject")
        self.assertEqual(valid["payload"]["held_versions"], [5, 6])
        for versions in ([5], [4, 5, 6], [6], [5, 5, 6], [5, 6.0]):
            wrong = deepcopy(valid)
            wrong["payload"]["held_versions"] = versions
            with self.assertRaises(EhrRefusal):
                self.receive(wrong)
        self.receive(valid)
        self.request()

    def test_confirmation_and_terminal_transition_race_across_connections(self):
        ticket = self.hold()
        self.trial.edit({"preferred_name": "Synthetic Updated"})
        notice = self.chart.decide(ticket, "confirm")
        start = Barrier(2, timeout=8)

        def change(revoke):
            store = PublicationJournal(self.trial.path)
            try:
                self.trial.links = store
                pub = self.trial.publisher()
                start.wait()
                if revoke:
                    return pub.reviews.revoke({"link_id": self.key, "reason": "wrong_patient"})
                return pub.reviews.receive(notice, access=self.access)
            finally:
                store.db.close()

        with ThreadPoolExecutor(max_workers=2) as pool:
            revoked, received = pool.map(change, (True, False))
        self.assertIn(received["payload"]["result"], ("received", "rejected"))
        self.restart()
        self.assertEqual(self.receive(notice)["payload"]["reject_reason"], "link_revoked")
        self.assertEqual(self.pub.drain(limit=10), [])
        self.assertFalse(any(job["state"] == "pending" for job in self.trial.links.queue()))
        self.assertEqual(self.trial.links.entry(self.key)["state"], "revoked")
        self.chart.accept(self.pub.reviews.outgoing(revoked["message_id"]))
        self.assertFalse(self.chart.links)

    def test_revocation_between_confirmation_and_dispatch_cancels_republication(self):
        ticket = self.hold()
        self.trial.move("Synthetic Latest")
        notice = self.chart.decide(ticket, "confirm")
        self.receive(notice)
        self.assertEqual(self.trial.links.queue()[-1]["state"], "pending")
        self.pub.reviews.revoke({"link_id": self.key, "reason": "wrong_patient"})
        self.assertEqual(self.trial.links.queue()[-1]["state"], "suppressed")
        self.assertEqual(self.receive(notice)["payload"]["reject_reason"], "link_revoked")
        self.assertEqual(self.pub.drain(limit=5), [])
        self.assertEqual(len(self.chart.updates), 1)

    def test_legacy_hold_entry_cannot_bypass_the_durable_publication_receipt(self):
        self.trial.edit({"birth_date": "1990-04-08"})
        replies = []

        def timeout(message):
            replies.append(PublicationChart.publish(self.chart, message))
            raise TimeoutError()

        with patch.object(self.chart, "publish", side_effect=timeout):
            self.assertEqual(self.trial.deliver_last(), "pending")
        with self.assertRaises(EhrRefusal):
            LinkReviews(self.trial.service()).record_hold(replies[0], access=self.access)
        self.pub.reviews.record_hold(replies[0], access=self.access)
        self.restart()
        self.assertEqual(self.pub.acknowledge(replies[0], access=self.access), "identity_review")
        self.assertEqual(len(self.trial.links.acks()), 1)
        self.receive(self.chart.decide(self.chart.compare(self.key), "confirm"))
        self.assertIsNotNone(self.trial.links.active(self.key))

    def test_confirmation_with_new_message_id_is_obsolete_and_late_ack_cannot_reopen(self):
        ticket = self.hold()
        delayed = self.chart.publish(self.chart.updates[0])
        self.trial.move("Synthetic Different")
        notice = self.chart.decide(ticket, "confirm")
        self.receive(notice)
        self.restart()
        with self.assertRaises(EhrRefusal):
            self.receive({**notice, "message_id": str(uuid4())})
        self.pub.acknowledge(delayed, access=self.access)
        self.assertIsNotNone(self.trial.links.active(self.key))
        self.assertEqual(len(self.trial.links.queue()), 2)
        self.assertEqual(self.pub.drain(limit=3), ["applied"])
        self.assertEqual(self.pub.patient_alerts("patient-1"), [])

    def test_superseded_while_held_does_not_advance_or_republish(self):
        ticket = self.hold()
        self.trial.edit({"preferred_name": "Synthetic Pending"})
        notice = self.chart.decide(ticket, "confirm")
        self.trial.links.db.execute("UPDATE links SET state='superseded' WHERE link_id=?", (self.key,))
        self.assertEqual(self.receive(notice)["payload"]["reject_reason"], "link_superseded")
        self.assertEqual(len(self.trial.links.queue()), 1)
        self.assertIsNone(self.trial.links.active(self.key))

    def test_chart_checks_comparison_and_reviewer_again_and_ends_the_hold_on_revocation(self):
        ticket = self.hold()
        with self.assertRaises(EhrRefusal):
            self.chart.decide({**ticket, "version": 3}, "confirm")
        original = self.chart.reviewer
        self.chart.reviewer = "someone-else"
        with self.assertRaises(EhrRefusal):
            self.chart.decide(ticket, "confirm")
        self.chart.reviewer = original
        self.receive(self.chart.revoke(self.key))
        for action in ("confirm", "reject"):
            with self.assertRaises(EhrRefusal):
                self.chart.decide(ticket, action)
        self.assertEqual(self.chart.versions[self.key], 1)
        self.assertNotIn(self.key, self.chart.holds)
        self.assertEqual(self.pub.patient_alerts("patient-1"), [])

    def test_loss_of_review_permission_after_queue_insert_rolls_back_reassertion(self):
        self.rejected()
        request = self.request()
        original = self.trial.grant
        insert = self.trial.links.enqueue_update

        def disable(*args):
            insert(*args)
            self.trial.grant = replace(original, active=False)

        with patch.object(self.trial.links, "enqueue_update", disable):
            with self.assertRaises(RegistryAccessDenied):
                self.pub.reviews.reassert(request)
        self.trial.grant = original
        self.restart()
        self.assertEqual(self.request(), request)
        self.assertEqual(len(self.trial.links.queue()), 1)
        self.assertIsNone(self.trial.links.active(self.key))

    def test_projection_must_match_the_version_shown_to_staff(self):
        self.rejected()
        self.trial.move("Synthetic New address")
        with self.assertRaises(ApiFault) as exc:
            self.pub.patient_alerts("patient-1", expected_version=2)
        self.assertEqual(exc.exception.code, "stale_revision")

    def test_failed_receipt_commit_rolls_back_decision_and_inserted_message(self):
        ticket = self.hold()
        self.trial.move("Synthetic Changed")
        notice = self.chart.decide(ticket, "confirm")
        with patch.object(self.trial.links, "remember", side_effect=OSError()):
            with self.assertRaises(OSError):
                self.receive(notice)
        self.restart()
        self.assertEqual(len(self.trial.links.queue()), 1)
        self.assertIsNone(self.trial.links.active(self.key))
        self.receive(notice)
        self.assertEqual(self.pub.drain(limit=5), ["applied"])

    def test_earlier_worker_lease_is_cancelled_when_the_current_snapshot_is_republished(self):
        self.trial.edit({"birth_date": "1990-04-08"})
        self.trial.move("Synthetic During review")
        one, two = self.trial.links.queue()
        self.assertIsNotNone(self.pub._reserve(two["message_id"]))
        self.assertEqual(self.pub.deliver(one["message_id"]), "identity_review")
        self.receive(self.chart.decide(self.chart.compare(self.key), "confirm"))
        self.assertEqual(self.trial.links.queue()[1]["state"], "suppressed")
        self.assertEqual(self.pub.deliver(two["message_id"]), "skipped")
        self.assertEqual(self.pub.drain(limit=5), ["applied"])
        self.assertEqual(self.chart.applied[self.key]["address"][0]["lines"], ["Synthetic During review"])
