"""Synthetic, two-application clinical-facts acceptance suite.

Run with both candidate packages on PYTHONPATH. Servers are loopback only.
No bench, site data, secrets or persistent application directories are used.
"""
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from dataclasses import replace
from contextlib import closing
from http.client import HTTPConnection
from socketserver import ThreadingMixIn
from wsgiref.simple_server import WSGIServer, WSGIRequestHandler, make_server
from pathlib import Path
import secrets
import sqlite3
from tempfile import TemporaryDirectory
from threading import Thread
import unittest
from uuid import uuid4

from open_chart.api.clinical_facts import Publisher, SignedEncounter
from open_chart.ehr_wire import Channel as ChartChannel, PINS as CHART_PINS, Refused as ChartError
from open_chart.ehr_wire import billing_endpoint as chart_endpoint, _number as chart_number
from open_practice.charting import read_billing_facts
from open_practice.clinical_facts import Receiver
from open_practice.ehr_wire import (
    Channel, CORRECT, FINAL, PINS, RETRACT, Refused, _number, billing_endpoint, pointer,
)
from open_practice.mock_openchart import read_mock_response

ENC = "OC-MOCK-000001"


def endpoint(application):
    class QuietHandler(WSGIRequestHandler):
        def log_message(self, *_):
            pass

    class Server(ThreadingMixIn, WSGIServer):
        pass

    server = make_server("127.0.0.1", 0, application, Server, QuietHandler)
    thread = Thread(target=server.serve_forever, args=(0.01,), daemon=True)
    thread.start()

    def post(packet):
        connection = HTTPConnection(*server.server_address, timeout=10)
        try:
            connection.request("POST", "/billing", packet)
            response = connection.getresponse()
            if response.status != 200:
                raise Refused("request_refused")
            return response.read()
        finally:
            connection.close()

    def stop():
        server.shutdown()
        thread.join()
        server.server_close()

    return post, stop


class Interoperability(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.chart_db = Path(temporary.name) / "chart.sqlite"
        self.practice_db = Path(temporary.name) / "practice.sqlite"
        self.access = "active"
        self.config = dict(tenant="SYN-TENANT", chart="openchart-test", practice="openpractice-test",
                           chart_patient="SYN-CHART", subscriber="SYN-SUBSCRIBER", link=str(uuid4()),
                           key=secrets.token_bytes(32), authorize=lambda: self.access)
        self.payload = deepcopy(read_mock_response(ENC)["payload"])
        self.payload["procedures"] = [{"id": "SYN-P", "version": 1, "encounter_ref": ENC,
                                       "code": {"system": "urn:synthetic", "code": "TEST"}}]
        self.confirmed = True
        self.condition = pointer("Condition", self.payload["conditions"][0])
        self.procedure = pointer("Procedure", self.payload["procedures"][0])
        self.encounter = pointer("Encounter", self.payload["encounter"])
        self.connect("2.0")
        self.read, stop = endpoint(chart_endpoint(lambda body: self.chart.respond(body)))
        self.addCleanup(stop)
        self.post, stop = endpoint(billing_endpoint(lambda body: self.practice.receive(body)))
        self.addCleanup(stop)

    def connect(self, version):
        self.client = Channel(**self.config, version=version, pin=PINS[version])
        self.server = ChartChannel(**self.config, version=version, pin=CHART_PINS[version])
        self.chart = Publisher(self.server, self.chart_db, clinician_source=self.signed)
        self.practice = Receiver(self.client, self.practice_db)

    def signed(self, scope, encounter):
        if scope != self.server.scope or encounter != ENC:
            return None
        confirmed = frozenset((c["id"], c["version"]) for c in self.payload["conditions"])
        return SignedEncounter(deepcopy(self.payload), confirmed if self.confirmed else frozenset())

    def visit(self):
        return self.practice.read(self.read, ENC)

    def deliver(self, packet):
        event = self.server.unpack("notify", packet)["message_id"]
        return self.server.unpack("receipt/" + event, self.post(packet))

    def legacy(self, refs, extra=(), reason=None, message=None):
        payload = {"resource_refs": refs, "supersedes": list(extra)}
        if reason is not None:
            payload["retraction_reason"] = reason
        data = message or self.chart._message(RETRACT, payload)
        return self.server.pack("notify", {**data, "payload": payload})

    def test_matching_pins_and_legacy_default(self):
        self.assertEqual(CHART_PINS, PINS)
        self.assertEqual(Channel(**self.config).version, "1.0")
        self.assertEqual(ChartChannel(**self.config).version, "1.0")
        raw = read_mock_response(ENC)
        self.assertTrue(read_billing_facts(ENC, raw).diagnoses)
        with self.assertRaises(ValueError):
            read_billing_facts(ENC, dict(raw, contract_version="2.0"))
        for version in PINS:
            self.connect(version)
            self.assertTrue(self.practice.read(self.read))
            self.assertEqual(self.visit().diagnoses, ("E11.9", "I10"))
            self.assertTrue(self.practice.eligible(self.procedure))
            self.assertEqual(self.deliver(self.chart.notify(FINAL, [self.encounter], encounter=ENC))["action"],
                             "read_final_facts")

    def test_intake_only_reports_no_capability(self):
        for version in PINS:
            self.connect(version)
            self.chart = Publisher(self.server, self.chart_db)
            self.assertFalse(self.practice.read(self.read))
            self.assertIsNone(self.visit())
            with self.assertRaises(ChartError):
                self.chart.notify(FINAL, [self.encounter], encounter=ENC)

    def test_version_digest_peer_and_request_binding(self):
        with self.assertRaises(Refused):
            replace(self.client, pin=PINS["1.0"])
        with self.assertRaises(Refused):
            replace(self.client, version="2.1")
        for channel in [replace(self.client, key=secrets.token_bytes(32)), replace(self.client, tenant="other"),
                        replace(self.client, link=str(uuid4())), replace(self.client, subscriber="other"),
                        Channel(**self.config)]:
            receiver = Receiver(channel, self.practice_db)
            with self.assertRaises(Refused):
                receiver.read(self.read, ENC)
        captured = []
        self.practice.read(lambda q: captured.append(self.read(q)) or captured[0], ENC)
        with self.assertRaises(Refused):
            self.practice.read(lambda q: captured[0], ENC)

    def test_reject_unsigned_unconfirmed_and_extra_content(self):
        self.confirmed = False
        with self.assertRaises(Refused):
            self.visit()
        self.confirmed = True
        self.payload["documentation_final"]["final"] = False
        with self.assertRaises(Refused):
            self.visit()
        self.payload["documentation_final"]["final"] = True
        self.payload["note"] = "SYN-FORBIDDEN"
        with self.assertRaises(Refused):
            self.visit()
        self.assertFalse(self.practice.eligible(self.condition))

    def test_correction_retires_old_version_until_signed_read(self):
        before = self.visit()
        current = dict(self.condition, version=2)
        row = self.payload["conditions"][0]
        row.update(version=2, supersedes=self.condition)
        row["code"]["code"] = "Z23"
        packet = self.chart.notify(CORRECT, [current], old=[self.condition], encounter=ENC)
        self.assertEqual(self.deliver(packet)["action"], "read_corrected_facts")
        self.assertFalse(self.practice.eligible(self.condition))
        self.assertFalse(self.practice.eligible(current))
        self.assertEqual(self.practice.affected_revisions(self.condition), [before.revision])
        self.assertEqual(self.practice.review_action(before.revision), "hold_for_review")
        self.assertEqual(self.practice.review_action(before.revision, submitted=True), "review_correction_or_void")
        after = self.visit()
        self.assertNotEqual(after.revision, before.revision)
        self.assertEqual(self.practice.review_action(after.revision), "unchanged")
        self.assertEqual(after.diagnoses[0], "Z23")
        self.assertTrue(self.practice.eligible(current))
        self.assertEqual(self.deliver(packet)["count"], 1)
        self.assertTrue(self.practice.eligible(current))

    def test_reject_missing_mismatched_or_stale_predecessor(self):
        self.visit()
        for old in [[], [self.procedure], [dict(self.condition, version=2)]]:
            with self.assertRaises(ChartError):
                self.chart.notify(CORRECT, [dict(self.condition, version=2)], old=old, encounter=ENC)
        self.assertTrue(self.practice.eligible(self.condition))

    def test_pointer_only_retraction_concurrent_retries_restart_conflict(self):
        self.visit()
        event = str(uuid4())
        packet = self.chart.notify(RETRACT, [self.procedure], reason="entered_in_error", event=event)
        self.assertEqual(packet, self.chart.notify(RETRACT, [self.procedure], reason="entered_in_error", event=event))
        with ThreadPoolExecutor(max_workers=4) as pool:
            receipts = list(pool.map(self.post, [packet] * 4))
        self.assertEqual(len(set(receipts)), 1)
        self.connect("2.0")
        self.assertEqual(self.post(packet), receipts[0])
        self.assertFalse(self.practice.eligible(self.procedure))
        self.assertTrue(self.practice.eligible(self.condition))
        with closing(sqlite3.connect(self.practice_db)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM receipts").fetchone()[0], 1)
        conflict = self.legacy([self.condition], message=self.server.unpack("notify", packet))
        with self.assertRaises(Refused):
            self.post(conflict)
        with self.assertRaises(Refused):
            self.visit()  # stale source cannot reintroduce the withdrawn version

    def test_legacy_neutral_union_and_explicit_single_target(self):
        self.connect("1.0")
        self.visit()
        explicit = self.deliver(self.legacy([self.condition], [self.procedure], "entered_in_error"))
        self.assertTrue(explicit["reconcile"])
        self.assertFalse(self.practice.eligible(self.condition))
        self.assertTrue(self.practice.eligible(self.procedure))
        neutral = self.deliver(self.legacy([self.encounter], [self.encounter, self.procedure]))
        self.assertEqual(neutral["count"], 2)
        self.assertFalse(self.practice.eligible(self.procedure))

    def test_v2_extra_targets_rejected_for_every_reason(self):
        self.visit()
        msg = self.chart._message(RETRACT, {"resource_refs": [self.condition]})
        for reason in [None, "withdrawn", "entered_in_error", "future_code"]:
            packet = self.legacy([self.condition], [self.encounter], reason, msg)
            with self.assertRaises(Refused):
                self.post(packet)
        for targets in [[self.encounter], [self.condition, self.procedure]]:
            with self.assertRaises(ChartError):
                self.chart.notify(RETRACT, targets, reason="entered_in_error")
        self.assertTrue(self.practice.eligible(self.condition))

    def test_undefined_code_normalized_before_replay_and_storage(self):
        self.visit()
        packet = self.legacy([self.condition], reason="future_code")
        msg = self.server.unpack("notify", packet)
        ack = self.deliver(packet)
        self.assertEqual(ack["reason"], "withdrawn")
        for reason in ["withdrawn", None, "another_code"]:
            self.assertEqual(self.deliver(self.legacy([self.condition], reason=reason, message=msg)), ack)
        with closing(sqlite3.connect(self.practice_db)) as db:
            self.assertEqual(db.execute("SELECT sum(total) FROM reason_counts").fetchone()[0], 1)
        self.assertNotIn(b"future_code", self.practice_db.read_bytes())

    def test_ended_link_historical_withdrawal_and_denied_replay(self):
        self.connect("1.0")
        self.visit()
        self.connect("2.0")
        self.access = "revoked"
        with self.assertRaises(Refused):
            self.visit()
        with self.assertRaises(ChartError):
            self.chart.notify(FINAL, [self.encounter], encounter=ENC)
        with self.assertRaises(ChartError):
            self.chart.notify(RETRACT, [dict(self.condition, id="other")], reason="withdrawn")
        packet = self.chart.notify(RETRACT, [self.procedure], reason="withdrawn")
        self.assertEqual(self.deliver(packet)["count"], 1)
        self.access = "denied"
        with self.assertRaises(Refused):
            self.post(packet)

    def test_guard_pending_read_and_keep_distinct_version(self):
        def concurrent(query):
            response = self.read(query)
            self.deliver(self.chart.notify(RETRACT, [self.condition], reason="withdrawn"))
            return response
        self.assertIsNone(self.practice.read(concurrent, ENC))
        self.assertFalse(self.practice.eligible(self.condition))
        self.payload["conditions"][0]["version"] = 2
        self.assertIsNotNone(self.visit())
        self.assertTrue(self.practice.eligible(dict(self.condition, version=2)))

    def test_revocation_during_read(self):
        def revoke(query):
            response = self.read(query)
            self.access = "superseded"
            return response
        with self.assertRaises(Refused):
            self.practice.read(revoke, ENC)
        self.access = "active"
        self.assertFalse(self.practice.eligible(self.condition))

    def test_v1_correction_then_v2_withdrawal_of_corrected_version(self):
        self.connect("1.0")
        first = self.visit()
        revised = dict(self.condition, version=2)
        self.payload["conditions"][0].update(version=2, supersedes=self.condition)
        self.deliver(self.chart.notify(CORRECT, [revised], old=[self.condition], encounter=ENC))
        next_visit = self.visit()
        self.assertNotEqual(first.revision, next_visit.revision)
        self.connect("2.0")
        self.deliver(self.chart.notify(RETRACT, [revised], reason="withdrawn"))
        self.assertFalse(self.practice.eligible(revised))
        self.assertEqual(self.practice.affected_revisions(revised), [next_visit.revision])
        self.assertEqual(self.practice.review_action(next_visit.revision), "hold_for_review")
        self.assertTrue(self.practice.eligible(self.procedure))

    def test_whole_encounter_withdrawal_requires_all_published_pointers(self):
        visit = self.visit()
        with self.assertRaises(ChartError):
            self.chart.notify(RETRACT, [self.encounter], reason="withdrawn")
        self.assertEqual(self.practice.review_action(visit.revision), "unchanged")
        refs = [self.encounter, self.condition, self.procedure,
                pointer("Condition", self.payload["conditions"][1])]
        packet = self.chart.notify(RETRACT, refs + [self.condition], reason="withdrawn")
        self.assertEqual(self.deliver(packet)["count"], 4)
        for target in refs:
            self.assertFalse(self.practice.eligible(target))
        self.assertEqual(self.practice.review_action(visit.revision), "hold_for_review")
        self.assertEqual(self.practice.review_action(visit.revision, submitted=True), "review_correction_or_void")

    def test_replayed_request_and_tampered_packet_fail_closed(self):
        request = self.client.pack("read", {"nonce": uuid4().hex, "encounter": ENC})
        self.read(request)
        with self.assertRaises(Refused):
            self.read(request)
        packet = self.chart.notify(RETRACT, [self.condition], reason="withdrawn")
        with self.assertRaises(Refused):
            self.post(packet + b" ")
        with self.assertRaises(Refused):
            self.post(request)

    def test_withdrawal_while_two_reads_are_pending(self):
        def outer(query):
            response = self.read(query)

            def inner(other_query):
                other_response = self.read(other_query)
                self.deliver(self.chart.notify(RETRACT, [self.condition], reason="withdrawn"))
                return other_response

            self.assertIsNone(self.practice.read(inner, ENC))
            return response
        self.assertIsNone(self.practice.read(outer, ENC))
        self.assertFalse(self.practice.eligible(self.condition))
        with closing(sqlite3.connect(self.practice_db)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM provisional").fetchone()[0], 0)

    def test_publisher_binds_events_to_actual_signed_version(self):
        self.visit()
        with self.assertRaises(ChartError):
            self.chart.notify(CORRECT, [dict(self.condition, version=2)], old=[self.condition], encounter=ENC)
        with self.assertRaises(ChartError):
            self.chart.notify(FINAL, [dict(self.encounter, id="other")], encounter=ENC)
        self.payload["documentation_final"]["final"] = False
        with self.assertRaises(ChartError):
            self.chart.notify(FINAL, [self.encounter], encounter=ENC)
        self.assertTrue(self.practice.eligible(self.condition))

    def test_wrong_subject_or_unsigned_message_never_updates_ledger(self):
        self.visit()
        msg = self.chart._message(RETRACT, {"resource_refs": [self.condition], "retraction_reason": "withdrawn"})
        msg["subject"]["ehr_patient"]["value"] = "SYN-OTHER"
        wrong_subject = self.server.pack("notify", msg)
        with self.assertRaises(Refused):
            self.post(wrong_subject)
        with self.assertRaises(Refused):
            self.post(b"unsigned")
        self.assertTrue(self.practice.eligible(self.condition))

    def test_revoked_link_accepts_only_previously_published_targets(self):
        self.visit()
        self.access = "superseded"
        self.chart = Publisher(self.server, self.chart_db)
        self.assertEqual(self.deliver(self.chart.notify(RETRACT, [self.procedure], reason="withdrawn"))["count"], 1)
        with self.assertRaises(ChartError):
            self.chart.notify(RETRACT, [dict(self.condition, version=9)], reason="withdrawn")

    def test_unknown_target_does_not_poison_future_read(self):
        outcome = self.deliver(self.legacy([self.condition], reason="withdrawn"))
        self.assertTrue(outcome["reconcile"])
        self.assertEqual(outcome["count"], 0)
        self.assertIsNotNone(self.visit())

    def _correction(self, prior):
        revised = dict(prior, version=prior["version"] + 1)
        self.payload["conditions"][0].update(version=revised["version"], supersedes=prior)
        packet = self.chart.notify(CORRECT, [revised], old=[prior], encounter=ENC)
        return revised, packet

    def _direct_response(self, query):
        # Independent signed peer to test receiver defenses without publisher validation.
        nonce = self.server.unpack("read", query)["nonce"]
        msg = self.chart._message("facts.result", self.payload)
        return self.server.pack("response/" + nonce, msg)

    def test_version_content_immutable_at_both_peers(self):
        initial = self.visit()
        for group, column in (("conditions", "code"), ("procedures", "code")):
            row = self.payload[group][0][column]
            original = row["code"]
            row["code"] = "Z23"
            with self.assertRaises(Refused):
                self.visit()
            with self.assertRaisesRegex(Refused, "changed_fact"):
                self.practice.read(self._direct_response, ENC)
            row["code"] = original
        self.assertEqual(initial, self.visit())

    def test_unlinked_successor_refused_by_both_peers(self):
        self.visit()
        self.payload["conditions"][0]["version"] = 2
        with self.assertRaises(Refused):
            self.visit()
        with self.assertRaisesRegex(Refused, "missing_predecessor"):
            self.practice.read(self._direct_response, ENC)
        self.assertTrue(self.practice.eligible(self.condition))
        self.assertFalse(self.practice.eligible(dict(self.condition, version=2)))

    def test_two_corrections_without_intermediate_read(self):
        initial = self.visit()
        middle, first = self._correction(self.condition)
        self.deliver(first)
        self.connect("2.0")
        latest, second = self._correction(middle)
        receipt = self.deliver(second)
        self.assertEqual(self.deliver(second), receipt)
        self.assertFalse(self.practice.eligible(middle))
        self.assertFalse(self.practice.eligible(latest))
        self.assertIsNotNone(self.visit())
        self.assertEqual(self.practice.review_action(initial.revision), "hold_for_review")
        self.assertTrue(self.practice.eligible(latest))
        self.assertFalse(self.practice.eligible(middle))
        self.assertFalse(self.practice.eligible(self.condition))

    def test_withdraw_unread_successor_blocks_later_signed_result(self):
        self.visit()
        new, correction = self._correction(self.condition)
        self.deliver(correction)
        result = self.deliver(self.chart.notify(RETRACT, [new], reason="withdrawn"))
        self.assertEqual(result["count"], 1)
        self.assertIsNone(self.practice.read(self._direct_response, ENC))
        self.assertFalse(self.practice.eligible(new))

    def test_revocation_before_correction_allows_historical_withdrawal(self):
        visit = self.visit()
        _, correction = self._correction(self.condition)
        self.access = "revoked"
        with self.assertRaisesRegex(Refused, "not_authorized"):
            self.practice.receive(correction)
        self.connect("2.0")
        self.chart = Publisher(self.server, self.chart_db)
        withdrawal = self.chart.notify(RETRACT, [self.condition], reason="withdrawn")
        self.assertEqual(self.deliver(withdrawal)["count"], 1)
        with self.assertRaises(Refused):
            self.practice.review_action(visit.revision)
        allowed = self.client.scope
        staff = Receiver(self.client, self.practice_db, authorize_review=lambda scope: scope == allowed)
        self.assertEqual(staff.affected_revisions(self.condition), [visit.revision])
        self.assertEqual(staff.review_action(visit.revision), "hold_for_review")
        self.assertEqual(staff.review_action(visit.revision, submitted=True), "review_correction_or_void")
        with self.assertRaises(Refused):
            staff.read(self.read, ENC)
        with self.assertRaises(Refused):
            staff.eligible(self.condition)

    def test_one_source_event_reaches_two_links_without_replay_collision(self):
        event = str(uuid4())
        ids = set()
        for _ in range(2):
            self.config["link"] = str(uuid4())
            self.connect("2.0")
            self.visit()
            packet = self.chart.notify(RETRACT, [self.condition], reason="withdrawn", event=event)
            ids.add(self.server.unpack("notify", packet)["message_id"])
            self.assertEqual(self.deliver(packet)["count"], 1)
            self.connect("2.0")
            self.assertEqual(self.chart.notify(RETRACT, [self.condition], reason="withdrawn", event=event), packet)
            self.assertFalse(self.practice.eligible(self.condition))
        self.assertEqual(len(ids), 2)

    def test_rotation_keeps_body_and_delivery_identity(self):
        self.visit()
        event = str(uuid4())
        original = self.chart.notify(RETRACT, [self.condition], reason="withdrawn", event=event)
        self.config["key"] = secrets.token_bytes(32)
        self.connect("2.0")
        with self.assertRaisesRegex(Refused, "invalid_binding"):
            self.practice.receive(original)
        retry = self.chart.notify(RETRACT, [self.condition], reason="withdrawn", event=event)
        self.assertNotEqual(original, retry)
        self.assertEqual(original.partition(b"\n")[2], retry.partition(b"\n")[2])
        self.assertEqual(self.deliver(retry)["count"], 1)
        self.assertFalse(self.practice.eligible(self.condition))
        with self.assertRaisesRegex(ChartError, "event_conflict"):
            self.chart.notify(RETRACT, [self.procedure], reason="withdrawn", event=event)
        self.access = "denied"
        with self.assertRaisesRegex(ChartError, "not_authorized"):
            self.chart.notify(RETRACT, [self.condition], reason="withdrawn", event=event)

    def test_uuid_spelling_cannot_resurrect_withdrawal(self):
        self.config["link"] = "abcd1234-1111-4222-aaaa-123456789012"
        self.connect("2.0")
        self.visit()
        self.deliver(self.chart.notify(RETRACT, [self.condition], reason="withdrawn"))
        original = self.client.scope
        self.config["link"] = self.config["link"].upper()
        self.connect("2.0")
        self.assertEqual(self.client.scope, original)
        self.assertEqual(self.server.scope, original)
        with self.assertRaises(Refused):
            self.visit()
        self.assertIsNone(self.practice.read(self._direct_response, ENC))
        self.assertFalse(self.practice.eligible(self.condition))

    def test_unrelated_pending_read_leaves_reconciliation_record(self):
        target = dict(self.condition, id="absent")
        packet = self.legacy([target], reason="withdrawn")

        def unmatched(query):
            response = self.read(query)
            receipt = self.deliver(packet)
            self.assertTrue(receipt["reconcile"])
            self.assertEqual(receipt["count"], 0)
            return response

        self.assertIsNotNone(self.practice.read(unmatched, ENC))
        self.assertTrue(self.deliver(packet)["reconcile"])
        with closing(sqlite3.connect(self.practice_db)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM provisional").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT count(*) FROM unresolved_withdrawals").fetchone()[0], 1)

    def test_first_snapshot_after_prior_correction(self):
        self.payload["conditions"][0].update(version=2, supersedes=self.condition)
        self.assertIsNotNone(self.visit())
        self.assertFalse(self.practice.eligible(self.condition))
        self.assertTrue(self.practice.eligible(dict(self.condition, version=2)))
        self.assertEqual(self.practice.affected_revisions(self.condition), [])

    def _recover_first_correction(self):
        latest, packet = self._correction(self.condition)
        retry = self.deliver(packet)
        self.assertEqual(retry, {"action": "read_corrected_facts", "retry": True, "count": 0})
        self.assertIsNotNone(self.visit())
        self.assertEqual(self.deliver(packet)["action"], "read_corrected_facts")
        self.assertTrue(self.practice.eligible(latest))
        self.assertFalse(self.practice.eligible(self.condition))

    def test_lost_initial_read_reconciles_via_signed_snapshot(self):
        def lost(query):
            self.read(query)
            raise TimeoutError
        with self.assertRaises(TimeoutError):
            self.practice.read(lost, ENC)
        self._recover_first_correction()

    def test_correction_after_final_before_initial_read(self):
        self.deliver(self.chart.notify(FINAL, [self.condition], encounter=ENC))
        self._recover_first_correction()

    def test_predecessor_withdrawal_and_correction_either_order(self):
        for reverse in (True, False):
            self.config["link"] = str(uuid4())
            self.connect("2.0")
            self.payload["conditions"][0].pop("supersedes", None)
            self.payload["conditions"][0]["version"] = 1
            self.visit()
            latest, correction = self._correction(self.condition)
            removal = self.chart.notify(RETRACT, [self.condition], reason="withdrawn")
            for packet in ([removal, correction] if reverse else [correction, removal]):
                self.deliver(packet)
            self.assertIsNotNone(self.visit())
            self.assertFalse(self.practice.eligible(self.condition))
            self.assertTrue(self.practice.eligible(latest))
            self.payload["conditions"][0].update(version=3, supersedes=self.condition)
            with self.assertRaisesRegex(Refused, "invalid_predecessor"):
                self.practice.read(self._direct_response, ENC)

    def test_v1_correction_requires_prior_before_recording_delivery(self):
        self.connect("1.0")
        self.visit()
        current = dict(self.condition, version=2)
        self.payload["conditions"][0].update(version=2, supersedes=self.condition)
        event = str(uuid4())
        for args in ({}, {"old": []}):
            with self.assertRaises(ChartError):
                self.chart.notify(CORRECT, [current], encounter=ENC, event=event, **args)
        valid = self.chart.notify(CORRECT, [current], old=[self.condition], encounter=ENC, event=event)
        self.assertEqual(self.deliver(valid)["count"], 1)
        self.assertIsNotNone(self.visit())

    def test_undefined_reasons_counted_per_receiving_tenant(self):
        for tenant in ("ORG-A", "ORG-B"):
            self.config["tenant"] = tenant
            self.connect("2.0")
            self.visit()
            packet = self.legacy([self.condition], reason="future_code")
            receipt = self.deliver(packet)
            self.assertEqual(receipt["reason"], "withdrawn")
            self.assertEqual(self.deliver(packet), receipt)
        with closing(sqlite3.connect(self.practice_db)) as db:
            rows = db.execute("SELECT total FROM reason_counts").fetchall()
            self.assertEqual(rows, [(1,), (1,)])

    def test_encounter_correction_before_read(self):
        for version in PINS:
            self.config["link"] = str(uuid4())
            self.connect(version)
            self.payload["encounter"]["version"] = 1
            self.deliver(self.chart.notify(FINAL, [self.encounter], encounter=ENC))
            revised = dict(self.encounter, version=2)
            self.payload["encounter"]["version"] = 2
            packet = self.chart.notify(CORRECT, [revised], old=[self.encounter], encounter=ENC)
            self.assertTrue(self.deliver(packet)["retry"])
            self.assertIsNotNone(self.visit())
            result = self.deliver(packet)
            self.assertEqual(result["count"], 1)
            self.assertEqual(self.deliver(packet), result)
            self.assertFalse(self.practice.eligible(self.encounter))
            self.assertTrue(self.practice.eligible(revised))

    def test_two_unread_corrections_reconcile_from_latest(self):
        self.deliver(self.chart.notify(FINAL, [self.condition], encounter=ENC))
        middle, first = self._correction(self.condition)
        current, second = self._correction(middle)
        for packet in (first, second):
            self.assertTrue(self.deliver(packet)["retry"])
        self.assertIsNotNone(self.visit())
        for packet in (second, first):
            accepted = self.deliver(packet)
            self.assertEqual(accepted["count"], 1)
            self.assertEqual(self.deliver(packet), accepted)
        self.assertFalse(self.practice.eligible(self.condition))
        self.assertFalse(self.practice.eligible(middle))
        self.assertTrue(self.practice.eligible(current))
        conflict = self.chart._message(CORRECT, {"resource_refs": [current], "supersedes": [self.condition]})
        tampered = self.server.pack("notify", conflict)
        with self.assertRaises(Refused):
            self.post(tampered)

    def test_encounter_notification_created_after_signed_successor_read(self):
        self.payload["encounter"]["version"] = 3
        latest = dict(self.encounter, version=3)
        middle = dict(self.encounter, version=2)
        self.assertIsNotNone(self.visit())
        packet = self.chart.notify(CORRECT, [latest], old=[middle], encounter=ENC)
        receipt = self.deliver(packet)
        self.assertEqual(receipt["count"], 1)
        self.assertEqual(self.deliver(packet), receipt)
        self.assertTrue(self.practice.eligible(latest))
        self.assertFalse(self.practice.eligible(middle))
        with self.assertRaisesRegex(ChartError, "invalid_predecessor"):
            self.chart.notify(CORRECT, [latest], old=[self.encounter], encounter=ENC)
        conflict = self.chart._message(CORRECT, {"resource_refs": [latest], "supersedes": [self.encounter]})
        conflicting_packet = self.server.pack("notify", conflict)
        with self.assertRaises(Refused):
            self.post(conflicting_packet)

    def test_mixed_batch_holds_prior_review_until_signed_reconciliation(self):
        template = deepcopy(self.payload)
        for version in PINS:
            for reverse in (False, True):
                self.payload = deepcopy(template)
                self.config["link"] = str(uuid4())
                self.connect(version)
                visit = self.visit()
                row = dict(self.payload["procedures"][0], id="NEW")
                self.payload["procedures"].append(row)
                prior = pointer("Procedure", row)
                self.deliver(self.chart.notify(FINAL, [prior], encounter=ENC))
                old = [self.encounter, prior]
                if reverse:
                    old.reverse()
                new = [dict(ref, version=2) for ref in old]
                row.update(version=2, supersedes=prior)
                self.payload["encounter"]["version"] = 2
                packet = self.chart.notify(CORRECT, new, old=old, encounter=ENC)
                pending = self.deliver(packet)
                self.assertTrue(pending["retry"])
                self.assertEqual(self.deliver(packet), pending)
                self.assertEqual(self.practice.review_action(visit.revision), "hold_for_review")
                self.assertFalse(any(self.practice.eligible(ref) for ref in old + new))
                self.assertIsNotNone(self.visit())
                result = self.deliver(packet)
                self.assertEqual(result["count"], 2)
                self.assertEqual(self.deliver(packet), result)
                self.assertTrue(all(self.practice.eligible(ref) for ref in new))
                self.assertFalse(any(self.practice.eligible(ref) for ref in old))

    def test_missing_intermediate_notification_holds_prior_evidence(self):
        first = self.visit()
        middle, delayed = self._correction(self.condition)
        latest, received = self._correction(middle)
        self.assertTrue(self.deliver(received)["retry"])
        self.assertFalse(self.practice.eligible(self.condition))
        self.assertEqual(self.practice.review_action(first.revision), "hold_for_review")
        self.assertIsNotNone(self.visit())
        self.assertEqual(self.deliver(received)["count"], 1)
        self.assertEqual(self.deliver(delayed)["count"], 1)
        self.assertFalse(self.practice.eligible(middle))
        self.assertTrue(self.practice.eligible(latest))
        self.assertEqual(self.practice.review_action(first.revision), "hold_for_review")

    def test_signed_snapshot_after_missed_notification(self):
        first = self.visit()
        middle, delayed = self._correction(self.condition)
        latest, received = self._correction(middle)
        self.assertIsNotNone(self.visit())
        self.assertTrue(self.practice.eligible(latest))
        self.assertEqual(self.practice.review_action(first.revision), "hold_for_review")
        for packet in (delayed, received):
            self.assertEqual(self.deliver(packet)["count"], 1)
        self.assertFalse(self.practice.eligible(middle))

    def test_delayed_first_read_cannot_cross_a_pending_version_gap(self):
        template = deepcopy(self.payload)
        for version in PINS:
            self.payload = deepcopy(template)
            self.config["link"] = str(uuid4())
            self.connect(version)
            notices = []

            def delayed(query):
                first = self.read(query)
                middle, earlier = self._correction(self.condition)
                latest, later = self._correction(middle)
                self.assertTrue(self.deliver(later)["retry"])
                notices.append((earlier, later, latest))
                return first

            self.assertIsNone(self.practice.read(delayed, ENC))
            self.connect(version)
            self.assertFalse(self.practice.eligible(self.condition))
            self.assertEqual(self.practice.affected_revisions(self.condition), [])
            self.assertIsNotNone(self.visit())
            earlier, later, latest = notices[0]
            self.assertEqual(self.deliver(later)["count"], 1)
            self.assertEqual(self.deliver(earlier)["count"], 1)
            self.assertTrue(self.practice.eligible(latest))
            self.assertFalse(self.practice.eligible(self.condition))

    def test_new_signed_encounter_holds_old_evidence_before_delayed_notice(self):
        for version in PINS:
            self.config["link"] = str(uuid4())
            self.connect(version)
            self.payload["encounter"]["version"] = 1
            prior = self.visit()
            self.payload["encounter"]["version"] = 3
            latest = dict(self.encounter, version=3)
            delayed = self.chart.notify(CORRECT, [latest], old=[self.encounter], encounter=ENC)
            current = self.visit()
            self.assertIsNotNone(current)
            self.assertEqual(self.practice.review_action(prior.revision), "hold_for_review")
            self.assertFalse(self.practice.eligible(self.encounter))
            self.assertTrue(self.practice.eligible(latest))
            with closing(sqlite3.connect(self.practice_db)) as db:
                count = db.execute("SELECT count(*) FROM fact_history WHERE scope=? AND previous IS NOT NULL",
                                   (self.client.scope,)).fetchone()[0]
                self.assertEqual(count, 0)
            result = self.deliver(delayed)
            self.assertEqual(result["count"], 1)
            self.assertEqual(self.deliver(delayed), result)
            self.assertEqual(current, self.visit())

    def test_exact_wire_numbers(self):
        for parse, error in ((_number, Refused), (chart_number, ChartError)):
            self.assertEqual(parse("1.25"), 1.25)
            for bad in ("1e500", "1e-500", "1.0000000000000000001", "9007199254740993.0"):
                with self.assertRaisesRegex(error, "schema_invalid"):
                    parse(bad)


if __name__ == "__main__":
    unittest.main(verbosity=2)
