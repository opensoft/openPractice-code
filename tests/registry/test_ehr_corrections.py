"""EB-09 and WI-06. Corrections are proposals until an authorized human decides."""

from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from dataclasses import replace
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier
from unittest import TestCase, skipUnless
from unittest.mock import patch
from uuid import uuid4

from open_practice.ehr_contract import EhrRefusal
from open_practice.registry.context import RegistryAccessDenied
from open_practice.registry.ehr_review import REVIEW_CAPABILITY
from open_practice.registry.transport import ApiFault
from ehr_link_fixture import synthetic_legal_name
from ehr_correction_fixture import CorrectionChart, CorrectionJournal, CorrectionTrial


SCHEMA = os.getenv("RATIFIED_PATIENT_LINK_SCHEMA")
NAME = synthetic_legal_name(corrected=True)
DOB = "1990-04-08"
PATIENT = "patient-1"


@skipUnless(SCHEMA, "requires the pinned patient link schema")
class CorrectionTests(TestCase):
    def setUp(self):
        folder = self.enterContext(TemporaryDirectory())
        self.t = CorrectionTrial(Path(folder), SCHEMA)
        self.addCleanup(self.t.close)
        self.enterContext(self.t.registry())
        self.chart = self.t.chart
        self.key = self.t.link(self.chart)
        self.access = self.chart.access(PATIENT)
        self.service = self.t.corrections()
        self.request = self.chart.request(self.key, {"legal_name": NAME})

    def read(self):
        return self.t.patient("practice", PATIENT)

    def submit(self, message=None):
        return self.service.receive(message or self.request, access=self.access)

    def pending(self):
        item, = self.service.work(PATIENT)
        return item

    def decision(self, outcome="applied", **extra):
        item = self.pending()
        return {"patient_id": PATIENT, "practice_id": "practice", "work_id": item["work_id"],
                "comparison": item["comparison"], "outcome": outcome, **extra}

    def decide(self, *args, **kwargs):
        return self.service.decide(self.decision(*args, **kwargs))

    def restart(self):
        self.t.reopen()
        self.service = self.t.corrections()

    def hold(self):
        self.t.edit({"birth_date": DOB})
        self.assertEqual(self.t.deliver_last(), "identity_review")
        return self.chart.compare(self.key)

    def test_registry_and_peer_use_marked_synthetic_correction_fields(self):
        original = self.read()[0]["legal_name"]
        snapshot = self.chart.requests[0]["payload"]["snapshot"]
        self.assertTrue(snapshot["legal_name"] == original)
        self.assertTrue(self.chart.patients["OC-1"]["name"] == " ".join(
            [*original["given"], original["family"]]
        ))
        self.submit()
        self.restart()
        item = self.pending()
        current = item["current"]["legal_name"]
        proposed = item["proposed"]["legal_name"]
        self.assertTrue(current == original and proposed == NAME)
        self.assertTrue(len(current["given"]) == 2 and current["given"] == proposed["given"])
        self.assertTrue(current["family"] != proposed["family"])
        for label, identity in (("current", current), ("requested", proposed)):
            with self.subTest(source=label):
                self.assertTrue(all(part.startswith("Synthetic-") for part in [
                    *identity["given"], identity["family"],
                ]))
        alternative = snapshot["confidential_communication"]
        lines = alternative["alternate_address"]["lines"]
        self.assertTrue(lines and all("Synthetic" in line for line in lines))
        telecom = alternative["alternate_telecom"]
        self.assertTrue(telecom and all(t["value"].startswith("synthetic.") for t in telecom))

    def test_staff_misspelling_is_only_received_until_explicit_approval(self):
        before = self.read()
        chart = deepcopy(self.chart.patients)
        ack = self.submit()
        request_id = self.request["payload"]["request_id"]
        self.assertEqual(ack["message_type"], "correction.ack")
        self.assertEqual(ack["correlation_id"], self.request["message_id"])
        self.assertEqual(ack["payload"], {"request_id": request_id, "result": "received"})
        self.assertEqual(self.read(), before)
        self.assertEqual(self.chart.patients, chart)
        self.assertFalse(self.t.links.queue() or self.t.links.resolutions())
        self.restart()
        self.assertEqual(self.submit(), ack)
        item = self.pending()
        self.assertEqual((item["age_seconds"], item["tier"], item["source"]), (0, 2, "ehr_staff_edit"))
        self.assertEqual(item["current"]["legal_name"]["family"], "Synthetic-Example")
        self.assertEqual(item["proposed"], {"legal_name": NAME})
        self.assertNotIn("birth_date", item["current"])
        self.assertNotIn("never-send", str(item))
        decision = self.decision()
        self.assertEqual(self.service.decide(decision)["outcome"], "applied")
        self.restart()
        current, version = self.read()
        self.assertEqual(current["legal_name"], NAME)
        self.assertNotEqual(before[0]["revision"], current["revision"])
        self.assertEqual(version, 2)
        self.assertEqual(self.service.work(PATIENT), [])
        with self.assertRaises(ApiFault):
            self.service.decide(decision)
        self.assertEqual(self.t.publisher().drain(limit=10), ["applied"])
        update = self.chart.updates[-1]["payload"]
        self.assertEqual(update["correction_request_id"], request_id)
        self.assertEqual(update["provenance"]["reason"], "correction_request_accepted")
        self.assertEqual(update["snapshot"]["legal_name"], NAME)
        self.assertEqual(update["changed_fields"], ["legal_name"])
        self.assertEqual(self.chart.applied[self.key]["legal_name"], NAME)
        resolution, = self.t.links.resolutions()
        self.assertEqual(resolution["payload"], {"request_id": request_id, "outcome": "applied",
                                                "demographic_version": 2})
        self.assertEqual(resolution["correlation_id"], self.request["message_id"])
        self.assertEqual(self.t.links.items()[0]["decider"], self.t.grant.roster_id)
        self.assertNotIn("Corrected", str(self.t.links.items()))
        self.assertNotIn("Corrected", str(resolution))

    def test_intake_birth_date_uses_normal_held_publication_and_excludes_other_site_request_id(self):
        other = CorrectionChart("another-site", SCHEMA)
        self.t.link(other)
        message = self.chart.request(self.key, {"birth_date": DOB}, source="intake_submission")
        self.submit(message)
        self.assertEqual(self.pending()["source"], "intake_submission")
        self.assertEqual(self.read()[0]["birth_date"], "1990-04-07")
        self.decide()
        self.assertEqual(self.read()[0]["birth_date"], DOB)
        for peer in (self.chart, other):
            self.assertEqual(self.t.publisher(peer).drain(limit=10), ["identity_review"])
        self.assertNotIn("correction_request_id", other.updates[0]["payload"])
        self.assertEqual(self.chart.updates[0]["payload"]["correction_request_id"], message["payload"]["request_id"])
        self.assertEqual(self.chart.applied[self.key]["birth_date"], "1990-04-07")

    def test_decline_requires_a_code_and_does_not_edit_or_publish(self):
        self.submit()
        before = self.read()
        for data in ({}, {"decline_reason": "unverified text"}, {"decline_reason": None}):
            with self.assertRaises(ApiFault):
                self.decide("declined", **data)
        self.decide("declined", decline_reason="source_value_verified")
        self.assertEqual(self.read(), before)
        self.assertFalse(self.t.links.queue())
        notice, = self.t.links.resolutions()
        self.assertEqual(notice["payload"], {"request_id": self.request["payload"]["request_id"],
                                             "outcome": "declined", "decline_reason": "source_value_verified"})

    def test_duplicate_delivery_cannot_replace_content_or_reset_the_receipt_clock(self):
        ack = self.submit()
        self.t.now += 4800
        same = {**self.request, "message_id": str(uuid4())}
        self.assertEqual(self.submit(same)["payload"], ack["payload"])
        self.restart()
        for original in (self.request, {**self.request, "message_id": str(uuid4())}):
            change = deepcopy(original)
            change["payload"]["proposed"]["legal_name"]["family"] = "Synthetic-Different"
            with self.assertRaises(EhrRefusal):
                self.submit(change)
        self.assertEqual(self.pending()["age_seconds"], 4800)
        self.assertEqual(self.pending()["proposed"]["legal_name"], NAME)
        self.assertEqual(len(self.t.links.items()), 1)

    def test_review_age_runs_from_receipt_and_escalates_exactly_once_even_when_held(self):
        ticket = self.hold()
        self.submit()
        self.t.now += 86399
        before = self.pending()
        self.assertEqual(before["link_state"], "identity_review")
        self.assertEqual(before["age_seconds"], 86399)
        for key in ("comparison", "proposed", "current"):
            self.assertNotIn(key, before)
        self.assertEqual(self.service.escalate(), 0)
        self.t.now += 1
        self.assertEqual(self.service.escalate(), 1)
        self.restart()
        self.assertEqual(self.service.escalate(), 0)
        self.assertEqual(self.t.links.raised_to(), ["controller", "cover"])
        self.assertTrue(self.pending()["overdue"])
        original = self.t.grant
        for viewer in ("cover", "controller"):
            self.t.grant = replace(original, roster_id=viewer)
            self.assertNotIn("comparison", self.pending())
        self.t.grant = original
        self.t.publisher().reviews.receive(self.chart.decide(ticket, "confirm"), access=self.access)
        self.assertEqual(self.pending()["age_seconds"], 86400)
        self.decide()
        self.assertEqual(self.read()[0]["legal_name"], NAME)

    def test_old_comparison_cannot_approve_or_decline_during_review_or_after_resolution(self):
        self.submit()
        accept = self.decision()
        decline = self.decision("declined", decline_reason="insufficient_evidence")
        ticket = self.hold()
        for request in (accept, decline):
            with self.assertRaises(ApiFault):
                self.service.decide(request)
        self.assertFalse(self.t.links.resolutions())
        self.t.publisher().reviews.receive(self.chart.decide(ticket, "confirm"), access=self.access)
        with self.assertRaises(ApiFault):
            self.service.decide(accept)
        self.assertEqual(self.pending()["link_state"], "active")

    def test_never_confirmed_registry_mirror_receives_work_then_closes_without_resolution(self):
        self.chart = CorrectionChart("mirror-chart", SCHEMA)
        self.t.seed_conflict(self.chart)
        self.key = self.t.link(self.chart)
        self.request = self.chart.request(self.key, {"legal_name": NAME})
        self.service = self.t.corrections(self.chart)
        self.access = self.chart.access(PATIENT)
        self.assertEqual(self.t.links.entry(self.key)["resolver"], "openpractice")
        self.assertEqual(self.submit()["payload"]["result"], "received")
        held = self.pending()
        self.assertEqual(held["link_state"], "identity_review")
        self.assertNotIn("comparison", held)
        row = self.t.links.entry(self.key)
        self.t.publisher(self.chart).reviews.resolve(
            {"link_id": self.key, "review_id": row["review_id"], "outcome": "revoked"},
        )
        self.assert_closed("revoked")

    def assert_closed(self, reason):
        self.t.now += 100000
        self.restart()
        self.assertEqual(self.service.work(PATIENT), [])
        self.assertEqual(self.service.escalate(), 0)
        item, = self.t.links.items()
        self.assertEqual((item["state"], item["reason"]), ("closed_unapplied", reason))
        self.assertFalse(self.t.links.resolutions())
        self.assertEqual(self.read()[0]["legal_name"]["family"], "Synthetic-Example")

    def test_supersession_during_review_closes_unapplied(self):
        self.hold()
        self.submit()
        self.t.supersede(self.key)
        self.assert_closed("superseded")

    def test_ehr_revocation_of_active_link_closes_unapplied_and_refuses_late_requests(self):
        self.submit()
        decision = self.decision()
        late = self.chart.request(self.key, {"birth_date": DOB})
        self.t.publisher().reviews.receive(self.chart.revoke(self.key), access=self.access)
        self.assert_closed("revoked")
        with self.assertRaises(ApiFault):
            self.service.decide(decision)
        self.assertEqual(self.submit(late)["payload"]["reject_reason"], "link_revoked")

    def test_registry_revocation_closes_unapplied(self):
        self.submit()
        self.t.publisher().reviews.revoke({"link_id": self.key, "reason": "wrong_patient"})
        self.assert_closed("revoked")

    def test_patient_mutation_or_extra_client_fields_invalidate_a_decision(self):
        self.submit()
        decision = self.decision()
        for bad in ({"proposed": {"birth_date": DOB}}, {"patient_id": "other"}, {"practice_id": "elsewhere"},
                    {"comparison": "not-a-ticket"}, {"decline_reason": "insufficient_evidence"}):
            with self.assertRaises((ApiFault, RegistryAccessDenied)):
                self.service.decide({**decision, **bad})
        self.t.move("Synthetic Different home")
        with self.assertRaises(ApiFault):
            self.service.decide(decision)
        self.assertFalse(self.t.links.resolutions())
        self.assertEqual(self.read()[0]["legal_name"]["family"], "Synthetic-Example")

    def test_missing_authority_and_unassigned_rosters_cannot_view_or_decide(self):
        self.submit()
        request = self.decision()
        original = self.t.grant
        for grant in (replace(original, active=False), replace(original, office_ids={"wrong"}),
                      replace(original, actor_kind="agent"), replace(original, roster_id="cover"),
                      replace(original, party_id="party-1"),
                      replace(original, capabilities=original.capabilities - {"patient.update"}),
                      replace(original, capabilities=original.capabilities - {REVIEW_CAPABILITY})):
            self.t.grant = grant
            if grant.roster_id == "cover":
                self.assertEqual(self.service.work(PATIENT), [])
            else:
                with self.assertRaises(RegistryAccessDenied):
                    self.service.work(PATIENT)
            with self.assertRaises(RegistryAccessDenied):
                self.service.decide(request)
        self.t.grant = original
        self.assertIn("comparison", self.pending())

    def test_bad_issuer_subject_digest_and_proposal_cannot_create_work(self):
        for bad in ({"issuer": "foreign"}, {"link_id": str(uuid4())},
                    {"subject": {**self.request["subject"], "ehr_patient": {"value": "wrong"}}}):
            with self.assertRaises(EhrRefusal):
                self.submit({**self.request, **bad})
        for bad in ({"digest": "bad"}, {"purpose": "billing"}, {"subject": "another-patient"}):
            with self.assertRaises(EhrRefusal):
                self.service.receive(self.request, access=replace(self.access, **bad))
        for fields in (["legal_name", "legal_name"], ["birth_date"]):
            message = deepcopy(self.request)
            message["message_id"] = str(uuid4())
            message["payload"]["fields"] = fields
            self.assertEqual(self.submit(message)["payload"]["reject_reason"], "schema_invalid")
        self.assertFalse(self.t.links.items())

    def test_commit_failure_does_not_leave_an_applied_change_or_outbox_entry(self):
        self.submit()
        decision = self.decision()
        before = self.read()
        with patch.object(self.t.links, "enqueue", side_effect=OSError()):
            with self.assertRaises(OSError):
                self.service.decide(decision)
        self.restart()
        self.assertEqual(self.read(), before)
        self.assertFalse(self.t.links.queue() or self.t.links.resolutions())
        self.assertEqual(self.pending()["proposed"]["legal_name"], NAME)

    def test_resolution_retry_reuses_message_and_requires_a_matching_receipt(self):
        self.submit()
        self.decide()
        notice, = self.t.links.resolutions()
        reviews = self.t.publisher().reviews
        key = notice["message_id"]
        self.assertEqual(reviews.outgoing(key), notice)
        ack = self.chart.accept(notice)
        self.restart()
        reviews = self.t.publisher().reviews
        self.assertEqual(reviews.outgoing(key), notice)
        self.assertEqual(self.chart.accept(notice), ack)
        with self.assertRaises(EhrRefusal):
            reviews.acknowledge({**ack, "correlation_id": str(uuid4())}, access=self.access)
        reviews.acknowledge(ack, access=self.access)
        self.assertIsNone(reviews.outgoing(key))

    def test_concurrent_accept_and_decline_commit_one_decision(self):
        self.submit()
        accept = self.decision()
        decline = self.decision("declined", decline_reason="insufficient_evidence")
        barrier = Barrier(2, timeout=10)

        def decide(request):
            self.t.links = CorrectionJournal(self.t.path)
            try:
                service = self.t.corrections()
                barrier.wait()
                return service.decide(request)["outcome"]
            except ApiFault:
                return "stale"
            finally:
                self.t.links.db.close()

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(decide, (accept, decline)))
        self.assertEqual(results.count("stale"), 1)
        notice, = self.t.links.resolutions()
        applied = notice["payload"]["outcome"] == "applied"
        self.assertEqual(self.read()[1], 2 if applied else 1)
        self.assertEqual(len(self.t.links.queue()), int(applied))

    def test_shared_party_edit_without_a_role_revision_invalidates_the_staff_comparison(self):
        self.submit()
        decision = self.decision()
        patient, version = self.read()
        self.t.save({**patient, "legal_name": {"single": "Synthetic-Different"}})
        self.assertEqual(self.read()[0]["revision"], patient["revision"])
        self.assertEqual(self.read()[1], version)
        with self.assertRaises(ApiFault):
            self.service.decide(decision)
        self.assertEqual(self.read()[0]["legal_name"], {"single": "Synthetic-Different"})
        self.assertEqual(self.pending()["current"]["legal_name"], {"single": "Synthetic-Different"})
        self.assertFalse(self.t.links.resolutions())

    def test_a_linked_party_cannot_decide_their_own_correction(self):
        self.submit()
        self.t.grant = replace(self.t.grant, party_id="linked-party")
        with self.assertRaises(RegistryAccessDenied):
            self.service.work(PATIENT)

    def test_cover_can_decide_the_due_item_without_reading_a_later_proposal(self):
        self.submit()
        original = self.decision()
        self.t.now += 86400
        self.assertEqual(self.service.escalate(), 1)
        self.submit(self.chart.request(self.key, {"birth_date": DOB}))
        self.t.grant = replace(self.t.grant, roster_id="cover")
        item = self.pending()
        self.assertEqual(item["fields"], ["legal_name"])
        with self.assertRaises(ApiFault):
            self.service.decide(original)
        self.decide("declined", decline_reason="insufficient_evidence")
        self.assertEqual(self.t.links.items()[0]["decider"], "cover")
        self.assertEqual(self.t.links.items()[1]["state"], "pending")

    def test_change_of_grant_at_commit_rolls_back_decision_patient_and_queue(self):
        self.submit()
        decision = self.decision()
        before = self.read()
        insert = self.t.links.enqueue
        original = self.t.grant

        def disable(notice):
            insert(notice)
            self.t.grant = replace(original, active=False)

        with patch.object(self.t.links, "enqueue", disable):
            with self.assertRaises(RegistryAccessDenied):
                self.service.decide(decision)
        self.t.grant = original
        self.restart()
        self.assertEqual(before, self.read())
        self.assertFalse(self.t.links.resolutions() or self.t.links.queue())
        self.pending()

    def test_tampered_proposal_cannot_be_applied_or_disclosed(self):
        self.submit()
        decision = self.decision()
        self.t.links.db.execute("UPDATE corrections SET sealed=?", (b"tampered",))
        with self.assertRaises(EhrRefusal):
            self.service.decide(decision)
        with self.assertRaises(EhrRefusal):
            self.pending()
        self.assertFalse(self.t.links.queue() or self.t.links.resolutions())

    def test_replaced_request_correlation_blocks_resolution_and_publication(self):
        self.submit()
        decision = self.decision()
        self.t.links.db.execute("UPDATE corrections SET message_id=?", (str(uuid4()),))
        with self.assertRaises(EhrRefusal):
            self.service.decide(decision)
        self.assertFalse(self.t.links.queue() or self.t.links.resolutions())
        self.assertEqual(self.read()[1], 1)

    def test_valid_but_altered_resolution_cannot_be_dispatched(self):
        self.submit()
        self.decide("declined", decline_reason="source_value_verified")
        notice, = self.t.links.resolutions()
        notice["payload"]["decline_reason"] = "insufficient_evidence"
        self.t.links.db.execute("UPDATE notices SET content=?", (json.dumps(notice),))
        with self.assertRaises(EhrRefusal):
            self.t.publisher().reviews.outgoing(notice["message_id"])

    def test_fields_only_request_requires_an_actual_replacement_before_applying(self):
        self.submit(self.chart.request(self.key, None, fields=["birth_date"]))
        self.assertFalse(self.pending()["can_apply"])
        with self.assertRaises(ApiFault):
            self.decide()
        self.decide("declined", decline_reason="insufficient_evidence")
        self.assertFalse(self.t.links.queue())

    def test_one_name_and_coded_audit_use_the_normal_patient_and_party_update(self):
        self.submit(self.chart.request(self.key, {"legal_name": {"family": "Synthetic-Mononym"}}))
        self.assertEqual(self.pending()["proposed"]["legal_name"], {"single": "Synthetic-Mononym"})
        self.decide()
        item, = self.t.links.items()
        audit = json.loads(self.t.tokens.cipher.decrypt(item["audit"]))
        self.assertEqual(audit["before"]["legal_name"]["family"], "Synthetic-Example")
        self.assertEqual(audit["after"]["legal_name"], {"single": "Synthetic-Mononym"})
        self.assertEqual(audit["reason"], "verified_correction")
        self.assertNotIn("Mononym", str(item))
        self.assertEqual(self.t.deliver_last(), "applied")
        self.assertEqual(self.chart.applied[self.key]["legal_name"], {"given": ["Synthetic-Mononym"]})

    def test_receipt_write_failure_cannot_leave_orphan_work(self):
        with patch.object(self.t.links, "remember", side_effect=OSError()):
            with self.assertRaises(OSError):
                self.submit()
        self.restart()
        self.assertFalse(self.t.links.items())
        self.assertEqual(self.submit()["payload"]["result"], "received")
        self.pending()

    def test_asynchronous_decision_waits_during_a_new_hold_and_is_suppressed_on_revocation(self):
        self.submit()
        self.decide("declined", decline_reason="insufficient_evidence")
        message, = self.t.links.resolutions()
        self.hold()
        reviews = self.t.publisher().reviews
        self.assertIsNone(reviews.outgoing(message["message_id"]))
        self.assertTrue(self.t.links.pending(message["message_id"]))
        reviews.revoke({"link_id": self.key, "reason": "wrong_patient"})
        self.assertIsNone(reviews.outgoing(message["message_id"]))
        self.assertIsNone(self.t.links.pending(message["message_id"]))
