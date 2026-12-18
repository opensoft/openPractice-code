"""EB-06 and EB-07 through the synthetic registry, real contact projection and pinned schema."""

from copy import deepcopy
from dataclasses import replace
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase, skipUnless
from unittest.mock import patch
from uuid import uuid4

from open_practice.ehr_contract import EhrRefusal
from open_practice.registry.context import RegistryAccessDenied
from open_practice.registry.ehr_publication import Publications
from open_practice.registry.ehr_review import LinkReviews
from ehr_publication_fixture import PublicationTrial, PublicationChart


SCHEMA = os.getenv("RATIFIED_PATIENT_LINK_SCHEMA")


@skipUnless(SCHEMA, "requires the ratified patient-link schema")
class PublicationTests(TestCase):
    def setUp(self):
        folder = self.enterContext(TemporaryDirectory())
        self.trial = PublicationTrial(Path(folder), SCHEMA)
        self.addCleanup(self.trial.close)
        self.enterContext(self.trial.registry())
        self.peer = self.trial.chart
        self.key = self.trial.link(self.peer)
        self.pub = self.trial.publisher()

    def test_address_change_queues_a_full_snapshot_for_each_active_site(self):
        second = PublicationChart("chart-second", SCHEMA)
        second_link = self.trial.link(second)
        self.trial.move("2 Synthetic Way")
        rows = self.trial.links.queue()
        self.assertEqual(len(rows), 2)
        self.assertEqual({r["link_id"] for r in rows}, {self.key, second_link})
        self.assertEqual({r["version"] for r in rows}, {2})
        self.assertEqual(len({r["message_id"] for r in rows}), 2)
        self.assertNotIn("Synthetic Way", str(rows))
        self.assertFalse(self.peer.updates or second.updates)
        self.assertEqual(self.pub.deliver(rows[0]["message_id"]), "applied")
        self.assertEqual(self.trial.publisher(second).deliver(rows[1]["message_id"]), "applied")
        self.assertEqual(self.peer.applied[self.key], second.applied[second_link])
        payload = self.peer.updates[0]["payload"]
        self.assertEqual(payload["changed_fields"], ["address"])
        self.assertIs(payload["identity_significant"], False)
        self.assertEqual(payload["provenance"], {
            "source": "staff", "reason": "staff_correction", "actor_ref": self.trial.grant.roster_id,
        })
        snapshot = payload["snapshot"]
        self.assertEqual(len(snapshot["address"]), 1)
        self.assertEqual(snapshot["address"][0], {
            "use": "home", "lines": ["2 Synthetic Way"], "city": "Denver", "state": "CO",
            "postal_code": "80202", "country": "US", "preferred": True, "period": {"start": self.trial.day},
        })
        self.assertEqual({item["system"] for item in snapshot["telecom"]}, {"phone", "email"})
        self.assertEqual(snapshot["preferred_language"], "es")
        self.assertEqual(snapshot["pronouns"], {"text": "she"})
        self.assertEqual(snapshot["gender_identity"], {"text": "Synthetic"})
        self.assertEqual(snapshot["administrative_status"], "active")
        self.assertEqual(snapshot["legal_name"]["family"], "Synthetic-Example")
        self.assertNotIn("never-send", str(payload))
        self.assertFalse({"coverage", "coverages", "guarantor", "balance", "notes"} & snapshot.keys())

    def test_link_and_updates_use_current_patient_instructions_and_only_inherit_restrictions(self):
        first = self.peer.requests[0]["payload"]["snapshot"]
        self.assertNotIn("never-send", str(first))
        self.trial.edit({"preferred_name": "Synthetic Annie"})
        self.assertEqual(self.trial.deliver_last(), "applied")
        policy = self.peer.applied[self.key]["confidential_communication"]
        self.assertEqual(policy, first["confidential_communication"])
        self.assertEqual(policy["restrictions"], ["no_home_mail", "no_text_messages", "no_voicemail"])
        self.assertEqual(policy["alternate_address"]["lines"], ["Synthetic PO Box 123"])
        self.assertEqual(policy["alternate_telecom"], [{"system": "email", "value": "synthetic.alternate@example.invalid"}])
        self.assertEqual(self.peer.destination(self.key, "postal_mail")["lines"], ["Synthetic PO Box 123"])
        self.assertEqual(self.peer.destination(self.key, "email")["address"], "synthetic.alternate@example.invalid")
        self.assertIsNone(self.peer.destination(self.key, "voicemail"))
        self.assertIsNone(self.peer.destination(self.key, "text_message"))

    def test_inactive_status_excludes_reason_and_preserves_chart(self):
        before = deepcopy(self.peer.patients)
        self.trial.deactivate()
        self.assertEqual(self.trial.deliver_last(), "applied")
        payload = self.peer.updates[0]["payload"]
        self.assertEqual(payload["changed_fields"], ["administrative_status"])
        self.assertEqual(payload["provenance"]["reason"], "status_change")
        self.assertEqual(payload["snapshot"]["administrative_status"], "inactive")
        self.assertFalse("deactivation_reason" in str(payload) or "deceased" in str(payload))
        self.assertEqual(before, self.peer.patients)

    def test_failing_the_second_enqueue_rolls_back_edit_version_and_both_messages(self):
        self.trial.link(PublicationChart("chart-second", SCHEMA))
        store = self.trial.links
        enqueue = store.enqueue_update

        def fail_second(*args):
            if store.queue():
                raise RuntimeError("simulated local write failure")
            enqueue(*args)

        previous = self.trial.patient("practice", "patient-1")
        with patch.object(store, "enqueue_update", fail_second), self.assertRaises(RuntimeError):
            self.trial.edit({"preferred_name": "Synthetic Unsaved"})
        self.trial.reopen()
        self.assertEqual(self.trial.patient("practice", "patient-1"), previous)
        self.assertEqual(self.trial.links.queue(), [])

    def test_offline_peer_is_never_called_by_edit_and_lost_reply_reuses_the_exact_message(self):
        with patch.object(self.peer, "access", side_effect=AssertionError("No inline peer access")):
            self.trial.edit({"preferred_name": "Synthetic First"})
        key = self.trial.links.queue()[0]["message_id"]
        process = self.peer.publish

        def lost(message):
            process(message)
            raise TimeoutError()

        with patch.object(self.peer, "publish", lost):
            self.assertEqual(self.pub.deliver(key), "pending")
        self.trial.reopen()
        self.assertEqual(self.trial.publisher().deliver(key), "duplicate")
        self.assertEqual(self.peer.updates[0], self.peer.updates[1])
        self.assertEqual(self.peer.applied[self.key]["preferred_name"], "Synthetic First")
        self.assertEqual(len(self.trial.links.acks()), 1)

    def test_version_eight_before_seven_and_republication_ignore_provenance(self):
        for version in range(2, 9):
            self.trial.edit({"preferred_name": f"Synthetic Name {version}"})
        seven, eight = self.trial.links.queue()[-2:]
        self.assertEqual(self.pub.deliver(eight["message_id"]), "applied")
        self.assertEqual(self.pub.deliver(seven["message_id"]), "stale")
        self.assertEqual(self.peer.applied[self.key]["preferred_name"], "Synthetic Name 8")
        message = deepcopy(self.peer.updates[0])
        message["message_id"] = str(uuid4())
        message["payload"]["provenance"]["reason"] = "republish_after_review"
        self.assertEqual(self.peer.publish(message)["payload"]["result"], "duplicate")
        message["message_id"] = str(uuid4())
        message["payload"]["snapshot"]["preferred_name"] = "Synthetic Different"
        self.assertEqual(self.peer.publish(message)["payload"]["reject_reason"], "version_content_conflict")
        self.assertEqual(self.peer.applied[self.key]["preferred_name"], "Synthetic Name 8")
        self.assertEqual([r["result"] for r in self.trial.links.acks()], ["applied", "stale"])

    def test_retry_budget_creates_one_roster_owned_work_item_and_no_health_data_in_alerts(self):
        self.trial.edit({"preferred_name": "Synthetic Sensitive example"})
        key = self.trial.links.queue()[0]["message_id"]
        with patch.object(self.peer, "publish", side_effect=TimeoutError("never-send")) as worker:
            self.assertEqual([self.pub.deliver(key) for _ in range(4)], ["pending", "pending", "work", "skipped"])
            self.assertEqual(worker.call_count, 3)
        self.trial.reopen()
        alerts = self.trial.publisher().patient_alerts("patient-1")
        self.assertEqual(alerts, [{"version": 2, "ehr_issuer": "chart-test", "owner": "staff-followup",
                                   "result": "work", "reason": None}])
        self.assertNotIn("Sensitive example", str(alerts))
        self.assertNotIn("never-send", str(alerts))

    def test_an_edit_can_commit_while_the_receiver_is_unresponsive(self):
        self.trial.edit({"preferred_name": "Synthetic First"})
        key = self.trial.links.queue()[0]["message_id"]

        def slow_receiver(message):
            self.assertFalse(self.trial.links.db.in_transaction)
            self.trial.edit({"preferred_name": "Synthetic Second"})
            raise TimeoutError()

        with patch.object(self.peer, "publish", slow_receiver):
            self.assertEqual(self.pub.deliver(key), "pending")
        self.assertEqual([r["version"] for r in self.trial.links.queue()], [2, 3])
        self.assertEqual(self.trial.deliver_last(), "applied")
        self.assertEqual(self.pub.deliver(key), "stale")
        self.assertEqual(self.peer.applied[self.key]["preferred_name"], "Synthetic Second")

    def test_revocation_suppresses_both_queued_messages_and_failed_retries(self):
        self.trial.edit({"preferred_name": "Synthetic First"})
        self.trial.edit({"preferred_name": "Synthetic Next"})
        first, second = self.trial.links.queue()
        with patch.object(self.peer, "publish", side_effect=TimeoutError()):
            self.assertEqual(self.pub.deliver(first["message_id"]), "pending")
        LinkReviews(self.trial.service()).revoke({"link_id": self.key, "reason": "wrong_patient"})
        self.trial.reopen()
        for row in (first, second):
            self.assertEqual(self.trial.publisher().deliver(row["message_id"]), "skipped")
        self.trial.edit({"preferred_name": "Synthetic Newest"})
        self.assertEqual([row["state"] for row in self.trial.links.queue()], ["suppressed", "suppressed"])
        self.assertFalse(self.peer.updates)

    def test_a_revocation_during_channel_setup_stops_the_pending_dispatch(self):
        self.trial.move("3 Synthetic Way")
        access = self.peer.access

        def revoke(patient):
            LinkReviews(self.trial.service()).revoke({"link_id": self.key, "reason": "wrong_patient"})
            return access(patient)

        with patch.object(self.peer, "access", revoke):
            self.assertEqual(self.trial.deliver_last(), "skipped")
        self.assertFalse(self.peer.updates)
        self.assertEqual(self.trial.links.queue()[0]["state"], "suppressed")

    def test_an_expired_worker_lease_reuses_the_original_envelope_after_restart(self):
        self.trial.edit({"preferred_name": "Synthetic First"})
        key = self.trial.links.queue()[0]["message_id"]
        reserved, _, _ = self.pub._reserve(key)
        self.assertEqual(self.pub.deliver(key), "skipped")
        self.trial.links.db.execute("UPDATE updates SET expires=0 WHERE message_id=?", (key,))
        self.trial.reopen()
        self.assertEqual(self.trial.publisher().deliver(key), "applied")
        self.assertEqual(self.peer.updates, [reserved])

    def test_different_issuer_cannot_dispatch_or_acknowledge_another_sites_job(self):
        self.trial.move("3 Synthetic Way")
        job = self.trial.links.queue()[0]
        other = PublicationChart("other-site", SCHEMA)
        with self.assertRaises(EhrRefusal):
            self.trial.publisher(other).deliver(job["message_id"])
        self.assertFalse(other.updates)
        self.assertEqual(self.pub.deliver(job["message_id"]), "applied")
        ack = self.peer.publish(self.peer.updates[0])
        with self.assertRaises(EhrRefusal):
            self.pub.acknowledge(ack, access=other.access("patient-1"))
        self.assertEqual(len(self.trial.links.acks()), 1)

    def test_acknowledgments_are_bound_to_dispatch_subject_version_and_content(self):
        self.trial.edit({"preferred_name": "Synthetic First"})
        self.assertEqual(self.trial.deliver_last(), "applied")
        access = self.peer.access("patient-1")
        ack = self.peer.publish(self.peer.updates[0])
        for field, invalid in (("demographic_version", 1), ("acked_message_id", str(uuid4())),
                               ("result", "rejected"), ("review_id", str(uuid4()))):
            modified = deepcopy(ack)
            modified["payload"][field] = invalid
            with self.subTest(field=field), self.assertRaises(EhrRefusal):
                self.pub.acknowledge(modified, access=access)
        self.assertEqual(len(self.trial.links.acks()), 1)
        self.assertEqual(self.pub.acknowledge(ack, access=access), "duplicate")
        self.assertEqual(self.pub.acknowledge(ack, access=access), "duplicate")
        self.assertEqual(len(self.trial.links.acks()), 2)
        ack["payload"]["result"] = "applied"
        with self.assertRaisesRegex(EhrRefusal, "version_content_conflict"):
            self.pub.acknowledge(ack, access=access)

    def test_date_of_birth_hold_is_visible_and_later_local_edits_do_not_publish(self):
        self.trial.edit({"birth_date": "1990-04-08"})
        self.assertEqual(self.trial.deliver_last(), "identity_review")
        self.assertTrue(self.peer.updates[0]["payload"]["identity_significant"])
        self.assertEqual(self.trial.links.entry(self.key)["state"], "identity_review")
        self.assertEqual(self.trial.links.acks()[0]["reason"], "date_of_birth_change_held")
        self.assertEqual(self.pub.patient_alerts("patient-1")[0]["result"], "identity_review")
        self.trial.edit({"preferred_name": "Synthetic Not yet published"})
        self.assertEqual(self.trial.patient("practice", "patient-1")[1], 3)
        self.assertEqual(self.peer.applied[self.key]["birth_date"], "1990-04-07")
        self.assertEqual(len(self.trial.links.queue()), 1)

    def test_invalid_demographic_payload_returns_one_coded_rejection_without_retry(self):
        def add_private_note(message):
            message["payload"]["snapshot"]["private_note"] = "Synthetic undisclosed content"

        self.assert_rejected_delivery(add_private_note, "schema_invalid")

    def test_unsupported_demographic_major_keeps_its_own_rejection_code(self):
        self.assert_rejected_delivery(lambda msg: msg.update(contract_version="2.0"), "unsupported_major_version")

    def assert_rejected_delivery(self, change, expected):
        self.trial.move("3 Synthetic Way")
        job, = self.trial.links.queue()
        mid = job["message_id"]
        original = deepcopy(self.peer.applied)
        receive = self.peer.publish

        def send_invalid_copy(message):
            # Simulate incompatible peer data after the worker validates its sealed job.
            damaged = deepcopy(message)
            change(damaged)
            reply = receive(damaged)
            self.assertEqual(reply["payload"], {
                "acked_message_id": mid, "demographic_version": job["version"],
                "result": "rejected", "reject_reason": expected,
            })
            self.assertEqual((reply["link_id"], reply["correlation_id"]), (self.key, mid))
            self.assertNotIn("Synthetic undisclosed content", str(reply))
            self.assertNotIn("3 Synthetic Way", str(reply))
            return reply

        with patch.object(self.peer, "publish", side_effect=send_invalid_copy) as send:
            with self.assertLogs("open_practice.ehr_contract", level="WARNING") as logs:
                self.assertEqual(self.pub.deliver(mid), "rejected")
            self.assertEqual(self.pub.deliver(mid), "skipped")
            send.assert_called_once()
        record, = logs.records
        self.assertEqual(json.loads(record.getMessage()), {
            "message_id": mid, "link_id": self.key, "reject_reason": expected,
        })
        self.assertIsNone(record.exc_info)
        self.assertNotIn("Synthetic undisclosed content", str(vars(record)))
        self.assertNotIn("3 Synthetic Way", str(vars(record)))
        self.assertEqual(self.peer.applied, original)
        self.assertEqual(self.peer.versions[self.key], 1)
        self.assertFalse(self.peer.updates or self.peer.accepted or self.peer.holds)
        self.trial.reopen()
        self.assertEqual(self.trial.publisher().drain(limit=1), [])
        alert, = self.trial.publisher().patient_alerts("patient-1")
        self.assertEqual((alert["result"], alert["reason"]), ("rejected", expected))
        receipt, = self.trial.links.acks()
        self.assertEqual((receipt["original"], receipt["result"], receipt["reason"]),
                         (mid, "rejected", expected))
        self.assertNotIn("Synthetic undisclosed content", str((alert, receipt)))
        self.assertNotIn("Synthetic undisclosed content", "".join(self.trial.links.db.iterdump()))
        self.trial.edit({"preferred_name": "Synthetic Next"})
        self.assertEqual(self.trial.deliver_last(), "applied")
        self.assertEqual(self.peer.versions[self.key], 3)

    def test_uncorrelatable_update_gets_no_ack_or_diagnostics(self):
        self.trial.move("4 Synthetic Way")
        job, = self.trial.links.queue()
        sent = json.loads(self.pub.links.tokens.cipher.decrypt(job["sealed"]))
        for key, invalid in (("message_id", "private"), ("link_id", str(uuid4())), ("link_id", []),
                             ("issuer", "another-practice"), ("subject", {}), ("contract", "other"),
                             ("message_type", "link.revoked"), ("payload", None),
                             ("demographic_version", True), ("demographic_version", 0)):
            message = deepcopy(sent)
            target = message["payload"] if key == "demographic_version" else message
            target[key] = invalid
            with self.subTest(field=key), self.assertNoLogs("open_practice.ehr_contract"):
                with self.assertRaises(EhrRefusal):
                    self.peer.publish(message)
        self.assertFalse(self.peer.updates or self.peer.accepted or self.peer.holds)
        self.assertEqual(self.trial.deliver_last(), "applied")

    def test_invalid_rejection_does_not_close_a_pending_job(self):
        self.trial.move("5 Synthetic Way")
        job, = self.trial.links.queue()
        mid = job["message_id"]
        rejection = self.peer._send(self.key, "demographics.ack", {
            "acked_message_id": mid, "demographic_version": job["version"],
            "result": "rejected", "reject_reason": "schema_invalid",
        }, correlation_id=mid)
        for key, value in (("acked_message_id", str(uuid4())), ("reject_reason", "private")):
            reply = deepcopy(rejection)
            reply["payload"][key] = value
            with self.subTest(field=key), patch.object(self.peer, "publish", return_value=reply):
                self.assertEqual(self.pub.deliver(mid), "pending")
                self.assertFalse(self.trial.links.acks() or self.pub.patient_alerts("patient-1"))
        self.assertEqual(self.pub.deliver(mid), "applied")
        self.assertEqual(self.peer.updates[0]["message_id"], mid)

    def test_rejected_remains_visible_without_a_second_send(self):
        self.trial.move("3 Synthetic Way")
        self.peer.revoke(self.key)
        self.assertEqual(self.trial.deliver_last(), "rejected")
        self.assertEqual(self.trial.deliver_last(), "skipped")
        self.trial.reopen()
        alert, = self.trial.publisher().patient_alerts("patient-1")
        self.assertEqual((alert["result"], alert["reason"]), ("rejected", "link_revoked"))
        self.assertEqual(len(self.peer.updates), 1)

    def test_work_address_is_saved_for_review_never_mislabeled_or_sent(self):
        self.trial.move("3 Synthetic Way", use="work")
        self.assertEqual(self.trial.deliver_last(), "skipped")
        self.assertEqual(self.pub.patient_alerts("patient-1")[0]["result"], "blocked")
        self.assertEqual(self.trial.load({"patient_id": "patient-1"})[-1]["values"]["use"], "work")
        self.assertFalse(self.peer.updates)
        self.trial.move("Synthetic Corrected", use="mailing")
        self.assertEqual(self.trial.deliver_last(), "applied")
        self.assertEqual(self.peer.applied[self.key]["address"][0]["use"], "mailing")

    def test_unreadable_pending_snapshot_and_mismatched_schema_cannot_send(self):
        self.trial.move("3 Synthetic Way")
        self.trial.links.db.execute("UPDATE updates SET sealed=?", (b"incorrect",))
        self.assertEqual(self.trial.deliver_last(), "skipped")
        self.assertEqual(self.pub.patient_alerts("patient-1")[0]["result"], "work")
        self.trial.edit({"preferred_name": "Synthetic First"})
        bad = replace(self.peer.access("patient-1"), digest="0" * 64)
        with patch.object(self.peer, "access", return_value=bad):
            self.assertEqual(self.trial.deliver_last(), "pending")
        self.assertFalse(self.peer.updates)

    def test_changed_permissions_during_write_roll_back_registry_change(self):
        original = self.trial.grant

        def write(patient):
            self.trial.save({**patient, "preferred_name": "Synthetic Denied"})
            self.trial.grant = replace(original, active=False)

        with self.assertRaises(RegistryAccessDenied):
            self.pub.edit("patient-1", "patient.update", write)
        self.assertEqual(self.trial.links.queue(), [])
        self.assertNotIn("preferred_name", self.trial.patient("practice", "patient-1")[0])
        with self.assertRaises(RegistryAccessDenied):
            self.pub.patient_alerts("patient-1")

    def test_unchanged_and_private_only_edits_do_not_advance_the_patient_version(self):
        self.trial.edit({"birth_date": "1990-04-07"})
        self.pub.edit("patient-1", "patient.update", lambda p: self.trial.save({**p, "notes": "never-send-again"}))
        self.assertEqual(self.trial.patient("practice", "patient-1")[1], 1)
        self.assertFalse(self.trial.links.queue())

    def test_publisher_requires_dated_registry_contacts_and_privacy(self):
        links = self.trial.service()
        links.as_of = None
        with self.assertRaises(ValueError):
            Publications(links, max_attempts=1, owner_roster="staff")

    def test_stale_and_conflicting_birth_dates_cannot_open_a_hold(self):
        self.trial.edit({"preferred_name": "Synthetic First"})
        self.assertEqual(self.trial.deliver_last(), "applied")
        message = deepcopy(self.peer.updates[0])
        message["payload"]["snapshot"]["birth_date"] = "1990-04-08"
        for version, result in ((1, "stale"), (2, "rejected")):
            message["message_id"] = str(uuid4())
            message["payload"]["demographic_version"] = version
            self.assertEqual(self.peer.publish(message)["payload"]["result"], result)
            self.assertEqual(self.peer.states[self.key], "active")
            self.assertNotIn(self.key, self.peer.holds)

    def test_held_restrictions_survive_terminal_transition_without_exposing_held_destinations(self):
        self.assertIsNotNone(self.peer.destination(self.key, "email"))

        def correct(patient):
            self.trial.save({**patient, "birth_date": "1990-04-08"})
            self.trial.directive("party-1", ["no_email"], {})

        self.pub.edit("patient-1", "patient.update", correct)
        self.assertEqual(self.trial.deliver_last(), "identity_review")
        self.assertEqual(self.peer.updates[-1]["payload"]["changed_fields"],
                         ["birth_date", "confidential_communication"])
        self.assertIsNone(self.peer.destination(self.key, "email"))
        self.assertIsNone(self.peer.destination(self.key, "voicemail"))
        conflict = deepcopy(self.peer.updates[-1])
        conflict["message_id"] = str(uuid4())
        conflict["payload"]["snapshot"]["confidential_communication"]["restrictions"] = []
        self.assertEqual(self.peer.publish(conflict)["payload"]["result"], "rejected")
        self.peer.revoke(self.key)
        self.assertNotIn(self.key, self.peer.holds)
        self.assertIsNone(self.peer.destination(self.key, "email"))
        self.assertIsNone(self.peer.destination(self.key, "voicemail"))
        self.assertEqual(self.peer.destination(self.key, "postal_mail")["lines"], ["Synthetic PO Box 123"])

    def test_alternate_conflict_blocks_delivery_including_pending_older_snapshot(self):
        self.trial.move("Synthetic New Home")
        self.pub.edit("patient-1", "patient.communication.update", lambda p: self.trial.directive(
            p["party_id"], ["no_home_mail"], {"email": {"address": "synthetic.different@example.invalid"}},
        ))
        self.trial.reopen()
        self.assertEqual([job["state"] for job in self.trial.links.queue()], ["suppressed", "blocked"])
        self.assertEqual(self.trial.publisher().patient_alerts("patient-1")[0]["result"], "blocked")
        self.assertEqual(self.trial.publisher().drain(limit=5), [])
        self.assertFalse(self.peer.updates)

    def test_worker_discovers_only_its_route_and_retries_once_per_batch_after_restart(self):
        other = PublicationChart("chart-second", SCHEMA)
        self.trial.link(other)
        self.trial.move("Synthetic New home")
        self.trial.edit({"preferred_language": "en"})
        self.trial.reopen()
        worker = self.trial.publisher()
        with self.assertRaises(ValueError):
            worker.drain(limit=-1)
        with patch.object(self.peer, "publish", side_effect=TimeoutError()):
            self.assertEqual(worker.drain(limit=5), ["pending", "pending"])
        self.assertFalse(other.updates)
        self.assertEqual([job["attempts"] for job in self.trial.links.queue()], [1, 0, 1, 0])
        self.assertEqual(worker.drain(limit=1), ["applied"])
        self.assertEqual(worker.drain(limit=5), ["applied"])
        self.assertEqual(worker.drain(limit=5), [])
        self.assertEqual(self.trial.publisher(other).drain(limit=5), ["applied", "applied"])
        self.assertEqual(self.peer.updates[-1]["payload"]["changed_fields"], ["preferred_language"])
        self.assertEqual([job["state"] for job in self.trial.links.queue()], ["acknowledged"] * 4)

    def test_a_valid_ack_for_a_previous_job_cannot_report_success_for_the_next_job(self):
        self.trial.edit({"preferred_name": "Synthetic First"})
        self.assertEqual(self.trial.deliver_last(), "applied")
        unrelated = self.peer.publish(self.peer.updates[0])
        self.trial.edit({"preferred_name": "Synthetic Second"})
        with patch.object(self.peer, "publish", return_value=unrelated):
            self.assertEqual(self.trial.deliver_last(), "pending")
        self.assertEqual(len(self.trial.links.acks()), 1)
        self.assertEqual(self.trial.deliver_last(), "applied")
        self.assertEqual(self.peer.applied[self.key]["preferred_name"], "Synthetic Second")
