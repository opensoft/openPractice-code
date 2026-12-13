"""EB-15 retractions and corrections through the pinned parser and linked synthetic visit."""

from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier
from types import SimpleNamespace
from unittest import TestCase, skipUnless
from unittest.mock import patch
from uuid import uuid4

from open_practice.charting import CONTRACT
from open_practice.clinical_handoff import SCHEMA_SHA256
from open_practice.ehr_contract import EhrRefusal
from open_practice.registry.clinical_changes import (
    CAPTURE, CORRECT, OPERATE, REVIEW, SUBMIT, WITHDRAW, ClinicalChanges, Delivery,
)
from open_practice.registry.context import RegistryAccessDenied
from open_practice.registry.ehr_review import LinkReviews, REVIEW_CAPABILITY
from open_practice.registry.transport import ApiFault
from clinical_changes_fixture import ClinicalJournal
from ehr_link_fixture import LinkedVisit, LinkTrial


PATIENT = os.getenv("RATIFIED_PATIENT_LINK_SCHEMA")
CLINICAL = os.getenv("RATIFIED_CLINICAL_FACTS_SCHEMA")
REF = "OC-MOCK-FLU-000001"
SUBSCRIBER = "BILLING-TEST-000001"
DRAFT = "OPC-000000001"
SENT = "OPC-000000002"
CHANNEL = "bound-channel"


def pointer(kind="Procedure", suffix="-PX-1", version=1):
    return {"resource_type": kind, "id": REF + suffix, "version": version}


def case(key=DRAFT, suffix="-PX-1"):
    return {
        "name": key, "chart_encounter_ref": REF, "subscriber_ref": SUBSCRIBER, "coverage_verified": True,
        "place_of_service": "60", "charges": [{
            "procedure_ref": REF + suffix, "procedure_code": "G0008", "charge": "25.00", "units": 1,
            "diagnosis_pointers": "1",
        }],
    }


@skipUnless(PATIENT and CLINICAL, "requires pinned patient-link and clinical schemas")
class ClinicalChangeTests(TestCase):
    def setUp(self):
        folder = Path(self.enterContext(TemporaryDirectory()))
        self.trial = LinkTrial(folder, PATIENT)
        self.addCleanup(self.trial.close)
        self.enterContext(patch.dict("sys.modules", frappe=SimpleNamespace(conf={
            "open_practice_novitas_test": 1, "open_practice_mock_clinical_facts": {"schema_path": CLINICAL},
        })))
        self.now = datetime(2026, 12, 10, 19, 10, tzinfo=timezone.utc)
        self.channels = {}
        self.trial.grant = replace(self.trial.grant, capabilities=self.trial.grant.capabilities | {
            CAPTURE, SUBMIT, REVIEW, OPERATE, REVIEW_CAPABILITY,
        })
        self.trial.patients[SUBSCRIBER] = dict(
            self.trial.patients.pop("patient-1"), patient_id=SUBSCRIBER, birth_date="1950-01-01",
            legal_name={"given": ["EXAMPLE"], "family": "DEMO-PATIENT1"},
        )
        self.trial.chart.patients["OC-1"].update(name="EXAMPLE DEMO-PATIENT1", birth_date="1950-01-01")
        self.restart()
        self.db.db.executemany("INSERT INTO staff VALUES ('practice','office',?,?)",
                               [("registrar-1", 0), ("cover-1", 0), ("operator", 1)])
        view = self.links.preview({"mode": "link_existing", "patient_id": SUBSCRIBER, "ehr_patient_id": "OC-1"})
        saved = self.links.confirm({"comparison": view["comparison"], "confirmed": True})
        self.key = saved["link_id"]
        self.peer = LinkedVisit(self.trial, self.key)
        self.link = self.db.active(self.key)
        self.grant = Delivery(self.links.route, self.link, WITHDRAW, "billing", "publisher",
                              CONTRACT, "1.0", SCHEMA_SHA256)
        self.channels[CHANNEL] = self.grant
        self.notice = self.peer.final_notification()
        self.notice.update(message_type=WITHDRAW, message_id=str(uuid4()), issued_at=self.now.isoformat(),
                           payload={"resource_refs": [pointer()], "retraction_reason": "withdrawn"})

    def restart(self):
        self.trial.close()
        self.db = self.trial.links = ClinicalJournal(self.trial.path, self.trial.tokens, self.channels)
        self.links = self.trial.service()
        self.changes = ClinicalChanges(self.links, schema=CLINICAL, now=lambda: self.now)

    def rows(self, sql):
        return [tuple(row) for row in self.db.db.execute(sql)]

    def stage(self, entry=None):
        return self.changes.stage(self.peer, self.key, entry or case())

    def submit(self):
        self.stage(case(SENT))
        self.changes.submit_simulated(self.peer, self.key, case(SENT))
        return self.rows("SELECT submission FROM evidence")[0][0]

    def revoke(self):
        LinkReviews(self.links).revoke({"link_id": self.key, "reason": "wrong_patient"})
        self.assertIsNone(self.peer.active_billing_session())

    def receive(self, message=None):
        return self.changes.receive(CHANNEL, message or self.notice)

    def work(self):
        return self.changes.work(self.key)

    def assert_clean(self):
        for table in ("clinical_events", "counts", "work"):
            self.assertFalse(self.rows("SELECT * FROM " + table))
        self.assertFalse(self.rows("SELECT 1 FROM facts WHERE guard IS NOT NULL"))

    def evidence(self):
        return [self.rows("SELECT * FROM " + table) for table in ("frozen", "restricted", "evidence")]

    def test_revoked_link_preserves_submitted_pair_and_reports_across_restart(self):
        self.stage()
        submission = self.submit()
        before = self.evidence()
        payload = self.db.reconstruct(submission)
        self.assertIn(b"SV1*HC:G0008", payload)
        self.assertIn(b"HI*ABK:Z23", payload)
        self.assertEqual(before[0][0][-1], sha256(payload).hexdigest())
        self.assertTrue(all(len(s) == 64 for s in before[2][0][-2:]))
        self.revoke()
        with patch.object(self.peer, "active_billing_session", side_effect=AssertionError("no chart access")), \
                patch("open_practice.mock_openchart.read_mock_response", side_effect=AssertionError("no read")):
            event = self.receive()
            self.restart()
            self.assertEqual(self.receive(), event)
            draft, submitted = self.work()
            self.assertEqual((draft["charge"], draft["kind"], draft["actions"]), (DRAFT, "hold", ()))
            self.assertEqual((submitted["charge"], submitted["actions"]), (SENT, ("correct", "void")))
            self.assertEqual(draft["owner"], "registrar-1")
            self.assertEqual(draft["reason"], "withdrawn by the EHR")
            self.assertEqual(self.rows("SELECT issuer,received FROM clinical_events"),
                             [("chart-test", self.now.isoformat())])
            self.changes.decide(self.key, submitted["id"], "void")
            with self.assertRaises(RegistryAccessDenied):
                self.changes.decide(self.key, submitted["id"], "correct")
            with self.assertRaises(RegistryAccessDenied):
                self.changes.decide(self.key, draft["id"], "void")
            self.restart()
            self.assertEqual(self.work()[1]["decision"], "void")
            self.assertEqual(self.work()[1]["actions"], ())
            self.assertEqual(self.db.entry(self.key)["state"], "revoked")
            self.assertEqual(self.db.reconstruct(submission), payload)
            self.assertEqual(self.evidence(), before)

    def test_active_link_does_not_rebill_a_withdrawn_version(self):
        self.stage()
        self.receive()
        self.restart()
        with self.assertRaises(ApiFault):
            self.stage(case(SENT))
        with self.assertRaises(ApiFault):
            self.changes.submit_simulated(self.peer, self.key, case())
        self.assertEqual(self.rows("SELECT id,submission FROM charges"), [(DRAFT, None)])
        self.assertEqual(self.evidence(), [[], [], []])
        self.assertIsNotNone(self.db.active(self.key))

    def test_wrong_subject_and_link_raise_only_identifier_exceptions(self):
        self.stage()
        wrong = deepcopy(self.notice)
        wrong["subject"]["ehr_patient"]["value"] = "somebody-else"
        other = dict(self.notice, link_id=str(uuid4()), message_id=str(uuid4()))
        for bad in [wrong, other]:
            with self.assertRaises(EhrRefusal):
                self.receive(bad)
        self.assert_clean()
        self.assertEqual(len(self.rows("SELECT * FROM mismatches")), 2)
        self.assertNotIn("somebody-else", str(self.rows("SELECT * FROM mismatches")))
        self.receive()
        self.assertEqual(len(self.work()), 1)

    def test_sender_authority_is_rechecked_before_retry_and_before_effects(self):
        self.stage()
        with patch.object(self.db, "delivery", side_effect=[self.grant, None]):
            with self.assertRaises(EhrRefusal):
                self.receive()
        self.assert_clean()
        original = self.receive()
        with patch.object(self.db, "delivery", side_effect=[self.grant, None]):
            with self.assertRaises(EhrRefusal):
                self.receive()
        self.assertEqual(self.receive(), original)
        self.assertEqual(len(self.work()), 1)

    def test_end_of_link_requires_explicit_historical_channel(self):
        self.stage()
        self.revoke()
        self.channels.clear()
        with patch.object(self.db, "acceptance", side_effect=AssertionError("prior outcome leaked")):
            with self.assertRaises(EhrRefusal):
                self.receive()
        self.assert_clean()

    def test_credential_route_and_schema_checked_before_replay(self):
        self.stage()
        self.receive()
        for bad in ({"contract": "other"}, {"digest": "0" * 64}, {"version": "2.0"}, {"role": "reader"},
                    {"operation": CORRECT}, {"purpose": "research"},
                    {"route": replace(self.links.route, practice_id="other")},
                    {"route": replace(self.links.route, office_id="other")},
                    {"link": replace(self.link, link_id=str(uuid4()))}):
            with self.subTest(bad=bad), patch.dict(self.channels, {CHANNEL: replace(self.grant, **bad)}), \
                    patch.object(self.db, "acceptance", side_effect=AssertionError("prior outcome leaked")):
                with self.assertRaises(EhrRefusal):
                    self.receive()

    def test_unauthorized_read_of_staff_options_and_operator_counts(self):
        self.submit()
        self.receive()
        item, = self.work()
        with self.assertRaises(RegistryAccessDenied):
            self.changes.exceptions()
        with patch.object(self.trial, "grant", replace(self.trial.grant, roster_id="cover-1")):
            self.assertFalse(self.work())
            with self.assertRaises(RegistryAccessDenied):
                self.changes.decide(self.key, item["id"], "correct")
        self.db.db.execute("DELETE FROM staff WHERE owner='registrar-1'")
        with self.assertRaises(RegistryAccessDenied):
            self.work()

    def test_removed_owner_before_delivery_routes_to_cover(self):
        self.stage()
        self.db.db.execute("DELETE FROM staff WHERE owner='registrar-1'")
        self.receive()
        with patch.object(self.trial, "grant", replace(self.trial.grant, roster_id="cover-1")):
            self.assertEqual(self.work()[0]["owner"], "cover-1")

    def test_unknown_identifier_or_version_records_an_exception_without_guard(self):
        self.stage()
        for ref in (pointer(version=2), pointer(suffix="-UNKNOWN"), pointer("Condition", "-PX-1")):
            self.receive(dict(self.notice, message_id=str(uuid4()), payload={"resource_refs": [ref]}))
        self.assertEqual(len(self.rows("SELECT * FROM mismatches")), 3)
        self.assertFalse(self.work())
        self.assertFalse(self.rows("SELECT guard FROM facts WHERE guard IS NOT NULL"))
        self.changes.submit_simulated(self.peer, self.key, case())

    def test_unsigned_visit_and_unknown_procedure_cannot_establish_provenance(self):
        with self.assertRaises(EhrRefusal):
            self.stage(case(suffix="-UNKNOWN"))
        message = self.peer.read_facts(REF, purpose="billing")
        message["payload"]["documentation_final"] = {"final": False}
        with patch.object(self.peer, "read_facts", return_value=message), self.assertRaises(ValueError):
            self.stage()
        self.assertFalse(self.rows("SELECT * FROM facts"))

    def retire_reply(self):
        from test_ehr_retention import authorities, sign

        route = self.links.route
        keys, cfg = authorities(route.practice_id, route.practice_issuer, route.ehr_issuer)
        self.db.retention = cfg
        mid, digest, received = self.rows("SELECT message,digest,received FROM clinical_events")[0]
        proof = sign(keys, cfg, "registry", mid, digest, received)
        with self.assertRaises(RegistryAccessDenied):
            self.changes.retire_withdrawal(mid, proof)
        with patch.object(self.trial, "grant", replace(self.trial.grant, roster_id="operator")):
            with self.assertRaises(EhrRefusal):
                self.changes.retire_withdrawal(mid, dict(proof, practice=proof["chart"]))
            self.changes.retire_withdrawal(mid, proof)
            self.changes.retire_withdrawal(mid, proof)

    def test_retire_only_the_reply_never_the_event_or_its_billing_evidence(self):
        self.stage()
        submission = self.submit()
        payload = self.db.reconstruct(submission)
        self.notice["payload"]["retraction_reason"] = "unmapped_reason"
        event = self.receive()
        before = self.work(), self.evidence(), self.rows("SELECT * FROM counts")
        self.now += timedelta(days=365)
        self.assertEqual(self.receive(), event)
        self.assertEqual(self.rows("SELECT guard FROM facts WHERE guard IS NOT NULL"), [(event,)])
        self.retire_reply()
        self.restart()
        self.notice["payload"].pop("retraction_reason")
        self.assertEqual(self.receive(), "outcome_retired")
        self.notice["payload"]["resource_refs"] = [pointer(version=2)]
        with self.assertRaises(EhrRefusal):
            self.receive()
        self.assertEqual(self.rows("SELECT guard FROM facts WHERE guard IS NOT NULL"), [(event,)])
        with self.assertRaises(ApiFault) as blocked:
            self.stage(case("OPC-000000003"))
        self.assertEqual(blocked.exception.code, "action_held")
        self.assertEqual(self.rows("SELECT event FROM retired_replies"), [(event,)])
        self.assertEqual(self.rows("SELECT outcome FROM clinical_events"), [(event,)])
        self.assertEqual(before, (self.work(), self.evidence(), self.rows("SELECT * FROM counts")))
        self.assertEqual(self.db.reconstruct(submission), payload)

    def operator_grant(self):
        return replace(self.trial.grant, roster_id="operator", office_ids=None, capabilities=frozenset({OPERATE}))

    def test_exception_access_tracks_the_only_current_practice_operator(self):
        self.notice["payload"]["retraction_reason"] = "unmapped_reason"
        self.receive()
        expected = [{"period": "2026-12-10", "total": 1}]
        run = self.db.db.execute
        run("INSERT INTO staff VALUES ('other','office','cover-1',1)")
        run("INSERT INTO staff VALUES ('practice','branch','operator',1)")
        operator = self.operator_grant()
        cover = replace(operator, roster_id="cover-1")

        def denied(grant):
            with patch.object(self.trial, "grant", grant), patch.object(self.db, "counts") as read:
                with self.assertRaises(RegistryAccessDenied):
                    self.changes.exceptions()
                read.assert_not_called()

        denied(cover)
        denied(replace(self.trial.grant, roster_id="operator"))
        denied(replace(operator, practice_id="other"))
        denied(replace(operator, actor_kind="integration"))
        denied(replace(operator, capabilities=operator.capabilities - {OPERATE}))
        with patch.object(self.trial, "grant", operator):
            self.assertEqual(self.changes.exceptions(), expected)
        run("UPDATE staff SET operator=1 WHERE owner='cover-1' AND practice='practice'")
        denied(operator)
        denied(cover)
        run("UPDATE staff SET operator=0 WHERE owner='operator'")
        denied(operator)
        with patch.object(self.trial, "grant", cover):
            self.assertEqual(self.changes.exceptions(), expected)
        run("UPDATE staff SET operator=0 WHERE practice='practice'")
        denied(cover)

    def test_exception_access_rechecked_after_read_and_fields_projected(self):
        row = {"period": "2026-12-10", "total": 1, "message": "private"}
        self.enterContext(patch.object(self.trial, "grant", self.operator_grant()))
        with patch.object(self.db, "counts", return_value=[row]):
            self.assertEqual(self.changes.exceptions(), [{"period": "2026-12-10", "total": 1}])
        with patch.object(self.db, "operator", side_effect=["operator", "cover-1"]):
            with self.assertRaises(RegistryAccessDenied):
                self.changes.exceptions()

    def test_unknown_code_is_sanitized_before_fingerprint_or_durable_write(self):
        self.stage()
        unknown = "unmapped_reason"
        self.notice["payload"]["retraction_reason"] = unknown
        original = deepcopy(self.notice)
        event = self.receive()
        self.assertEqual(original, self.notice)
        self.restart()
        self.now += timedelta(days=1)
        self.notice["payload"].pop("retraction_reason")
        self.assertEqual(self.receive(), event)
        self.notice["payload"]["retraction_reason"] = "withdrawn"
        self.assertEqual(self.receive(), event)
        self.assertEqual(self.work()[0]["reason"], "withdrawn by the EHR")
        self.assertNotIn(unknown, "\n".join(self.db.db.iterdump()))
        with patch.object(self.trial, "grant", self.operator_grant()):
            self.assertEqual(self.changes.exceptions(), [{"period": "2026-12-10", "total": 1}])

    def test_diagnosis_correction_offers_only_correction_and_never_changes_submitted_bytes(self):
        submission = self.submit()
        before = self.evidence()
        payload = self.db.reconstruct(submission)
        self.channels[CHANNEL] = replace(self.grant, operation=CORRECT)
        self.notice.update(message_type=CORRECT, payload={
            "resource_refs": [pointer("Condition", "-DX-1", 2)], "supersedes": [pointer("Condition", "-DX-1")],
        })
        event = self.receive()
        self.restart()
        self.assertEqual(self.receive(), event)
        item, = self.work()
        self.assertEqual(item["actions"], ("correct",))
        with self.assertRaises(RegistryAccessDenied):
            self.changes.decide(self.key, item["id"], "void")
        self.changes.decide(self.key, item["id"], "correct")
        self.assertEqual(self.work()[0]["decision"], "correct")
        self.assertEqual(self.evidence(), before)
        self.assertEqual(self.db.reconstruct(submission), payload)
        self.assertIn(b"HI*ABK:Z23", payload)
        self.revoke()
        with self.assertRaises(EhrRefusal):
            self.receive()

    def test_correction_requires_a_new_version_of_the_same_fact(self):
        self.stage()
        self.channels[CHANNEL] = replace(self.grant, operation=CORRECT)
        for payload in ({"resource_refs": [pointer(version=2)]},
                        {"resource_refs": [pointer()], "supersedes": [pointer()]},
                        {"resource_refs": [pointer(suffix="-OTHER", version=2)], "supersedes": [pointer()]}):
            with self.assertRaises(EhrRefusal):
                self.receive(dict(self.notice, message_type=CORRECT, payload=payload))
        self.assert_clean()

    def test_coded_retraction_only_affects_the_named_procedure_and_reports_extra_pointer(self):
        response = self.peer.read_facts(REF, purpose="billing")
        procedures = response["payload"]["procedures"]
        procedures.append(dict(procedures[0], id=REF+"-PX-2"))
        with patch.object(self.peer, "read_facts", return_value=response):
            self.stage()
            self.stage(case(SENT, "-PX-2"))
            self.notice["payload"].update(retraction_reason="entered_in_error", supersedes=[pointer("Encounter", "")])
            self.receive()
            self.assertEqual(self.rows("SELECT kind FROM facts WHERE guard IS NOT NULL"), [("Procedure",)])
            self.assertEqual(len(self.rows("SELECT * FROM mismatches")), 1)
            self.assertEqual([(w["charge"], w["reason"]) for w in self.work()], [(DRAFT, "entered_in_error")])
            self.changes.submit_simulated(self.peer, self.key, case(SENT, "-PX-2"))
            self.assertEqual(len(self.rows("SELECT * FROM evidence")), 1)

    def test_legacy_neutral_union_is_deduplicated_and_does_not_swallow_in_scope_target(self):
        self.stage()
        self.notice["payload"] = {
            "resource_refs": [pointer(suffix="-OTHER")], "supersedes": [pointer(), pointer()],
        }
        self.receive()
        self.assertEqual(len(self.work()), 1)
        self.assertEqual(len(self.rows("SELECT * FROM mismatches")), 1)
        self.assertEqual(self.rows("SELECT kind FROM facts WHERE guard IS NOT NULL"), [("Procedure",)])

    def test_whole_encounter_has_one_hold_for_multiple_targets(self):
        self.stage()
        refs = [pointer(), pointer("Condition", "-DX-1"), pointer("Encounter", "")]
        self.notice["payload"].update(resource_refs=refs)
        self.receive()
        self.assertEqual(len(self.work()), 1)
        self.assertEqual(len(self.rows("SELECT * FROM facts WHERE guard IS NOT NULL")), 3)
        self.assertEqual(self.rows("SELECT DISTINCT line FROM provenance"), [(1,)])

    def test_a_new_signed_version_can_be_charged_without_reactivating_the_old_version(self):
        self.stage()
        self.receive()
        msg = self.peer.read_facts(REF, purpose="billing")
        msg["payload"]["procedures"][0]["version"] = 2
        with patch.object(self.peer, "read_facts", return_value=msg):
            self.stage(case(SENT))
            self.changes.submit_simulated(self.peer, self.key, case(SENT))
        self.assertEqual(self.work()[0]["charge"], DRAFT)
        self.assertEqual(len(self.work()), 1)
        with self.assertRaises(ApiFault):
            self.stage(case("OPC-000000003"))

    def test_reusing_a_message_id_with_different_scope_or_body_is_refused(self):
        self.stage()
        self.receive()
        changed = dict(self.notice, payload={"resource_refs": [pointer("Encounter", "")]})
        with self.assertRaises(EhrRefusal) as failure:
            self.receive(changed)
        self.assertEqual(failure.exception.code, "version_content_conflict")
        self.assertEqual(self.rows("SELECT kind FROM facts WHERE guard IS NOT NULL"), [("Procedure",)])

    def test_atomic_failure_rolls_back_guard_work_and_count(self):
        self.stage()
        self.notice["payload"]["retraction_reason"] = "unmapped"
        with patch.object(self.db, "accept", side_effect=RuntimeError("late failure")):
            with self.assertRaises(RuntimeError):
                self.receive()
        self.restart()
        self.assert_clean()
        self.receive()
        self.assertEqual(len(self.work()), 1)
        self.assertEqual(self.rows("SELECT total FROM counts"), [(1,)])

    def test_concurrent_delivery_on_distinct_connections_commits_one_effect(self):
        self.stage()
        self.notice["payload"]["retraction_reason"] = "unexpected_value"
        barrier = Barrier(2)

        def deliver(_):
            journal = ClinicalJournal(self.trial.path, self.trial.tokens, self.channels)
            try:
                links = self.trial.service()
                links.journal = journal
                receiver = ClinicalChanges(links, schema=CLINICAL, now=lambda: self.now)
                barrier.wait(timeout=10)
                return receiver.receive(CHANNEL, self.notice)
            finally:
                journal.db.close()

        with ThreadPoolExecutor(max_workers=2) as pool:
            first, second = pool.map(deliver, range(2))
        self.assertEqual(first, second)
        self.restart()
        self.assertEqual(self.rows("SELECT outcome FROM clinical_events"), [(first,)])
        self.assertEqual(len(self.work()), 1)
        self.assertEqual(self.rows("SELECT total FROM counts"), [(1,)])

    def test_uppercase_message_uuid_is_the_same_delivery(self):
        self.stage()
        event = self.receive()
        repeated = dict(self.notice, message_id=self.notice["message_id"].upper())
        self.assertEqual(self.receive(repeated), event)
        self.assertEqual(len(self.work()), 1)

    def test_disjoint_withdrawals_cannot_authorize_two_conflicting_claim_actions(self):
        self.submit()
        self.receive()
        later = dict(self.notice, message_id=str(uuid4()), payload={
            "resource_refs": [pointer("Condition", "-DX-1")],
        })
        self.receive(later)
        self.assertEqual(len(self.rows("SELECT * FROM clinical_events")), 2)
        self.assertEqual(len(self.work()), 1)
        self.assertEqual(self.work()[0]["actions"], ("correct", "void"))

    def test_correct_then_withdraw_exposes_one_current_choice_and_rejects_stale_choice(self):
        self.submit()
        correction = dict(self.notice, message_type=CORRECT, message_id=str(uuid4()), payload={
            "resource_refs": [pointer("Condition", "-DX-1", 2)], "supersedes": [pointer("Condition", "-DX-1")],
        })
        with patch.dict(self.channels, {CHANNEL: replace(self.grant, operation=CORRECT)}):
            self.receive(correction)
        stale, = self.work()
        self.receive()
        with self.assertRaises(RegistryAccessDenied):
            self.changes.decide(self.key, stale["id"], "correct")
        self.assertEqual(len(self.work()), 1)
        self.assertEqual(self.work()[0]["actions"], ("correct", "void"))

    def test_later_delivery_does_not_reopen_a_decided_submission(self):
        self.submit()
        self.receive()
        task, = self.work()
        self.changes.decide(self.key, task["id"], "void")
        self.receive(dict(self.notice, message_id=str(uuid4())))
        self.assertEqual(len(self.work()), 1)
        self.assertFalse(self.work()[0]["actions"])

    def test_schema_digest_substitution_denied_before_replay(self):
        self.stage()
        self.receive()
        with patch.object(self.changes, "schema", PATIENT), self.assertRaises(EhrRefusal):
            self.receive()

    def test_subscriber_and_roster_change_together_requires_a_fresh_stage(self):
        from open_practice.tests.test_billing import LEGACY_DEMO_FAMILY
        from open_practice.test_subscriber_roster import RehearsalRoster

        name = self.trial.patients[SUBSCRIBER]["legal_name"]
        name["family"] = LEGACY_DEMO_FAMILY
        with patch("open_practice.test_subscriber_roster.CURRENT", RehearsalRoster.ORIGINAL):
            self.stage()
        name["family"] = "DEMO-PATIENT1"
        with self.assertRaises(ApiFault):
            self.changes.submit_simulated(self.peer, self.key, case())
        self.assertEqual(self.evidence(), [[], [], []])
        self.assertEqual(self.rows("SELECT submission FROM charges"), [(None,)])
        submission = self.submit()  # A separately staged and reviewed case.
        self.assertIn(b"NM1*IL*1*DEMO-PATIENT1*EXAMPLE*", self.db.reconstruct(submission))

    def test_billing_identity_changed_after_stage_blocks_test_submission(self):
        self.stage()
        self.trial.patients[SUBSCRIBER]["birth_date"] = "1950-02-02"
        with self.assertRaises((ApiFault, ValueError)):
            self.changes.submit_simulated(self.peer, self.key, case())
        self.assertEqual(self.evidence(), [[], [], []])

    def test_bad_clinical_pointer_or_metadata_never_records_an_event(self):
        self.stage()
        for message in [dict(self.notice, contract_version="2.0"), dict(self.notice, issuer="other"),
                        dict(self.notice, payload={"resource_refs": [pointer()], "notes": "forbidden"}),
                        dict(self.notice, payload={"resource_refs": [pointer("Encounter", "")],
                                                   "retraction_reason": "entered_in_error"}),
                        dict(self.notice, payload={"resource_refs": [pointer(version=True)]})]:
            with self.assertRaises(EhrRefusal):
                self.receive(message)
        self.assert_clean()

    def test_changed_service_or_rebound_charge_prevents_submission(self):
        self.stage()
        changed = case()
        changed["charges"][0]["charge"] = "50.00"
        with self.assertRaises(ApiFault):
            self.changes.submit_simulated(self.peer, self.key, changed)
        self.assertEqual(self.evidence(), [[], [], []])
        self.assertEqual(self.rows("SELECT submission FROM charges"), [(None,)])

    def test_edit_to_unchanged_resource_version_cannot_overwrite_provenance(self):
        self.stage()
        message = self.peer.read_facts(REF, purpose="billing")
        message["payload"]["procedures"][0]["performer_ref"] = "other"
        with patch.object(self.peer, "read_facts", return_value=message), self.assertRaises(EhrRefusal):
            self.changes.submit_simulated(self.peer, self.key, case())
        self.assertEqual(self.evidence(), [[], [], []])

    def test_superseded_link_accepts_a_pointer_without_reauthorizing_reads(self):
        self.stage()
        self.db.db.execute("UPDATE links SET state='superseded' WHERE link_id=?", (self.key,))
        with patch.object(self.peer, "read_facts", side_effect=AssertionError("unexpected read")):
            self.receive()
            self.assertEqual(self.work()[0]["kind"], "hold")
            with self.assertRaises(EhrRefusal):
                self.stage(case(SENT))

    def test_replacing_registry_key_cannot_erase_a_withdrawal(self):
        self.stage()
        self.receive()
        with patch.object(self.links, "tokens", type(self.trial.tokens)(b"X" * 32)), \
                self.assertRaises((ApiFault, EhrRefusal)):
            self.stage(case(SENT))
        self.assertEqual(self.rows("SELECT id FROM charges"), [(DRAFT,)])

    def test_two_active_links_sharing_the_same_resource_identifiers_never_share_charges(self):
        self.stage()
        other_id = "BILLING-TEST-000002"
        self.trial.patients[other_id] = dict(self.trial.patients[SUBSCRIBER], patient_id=other_id,
                                              legal_name={"given": ["EXAMPLE"], "family": "DEMO-PATIENT2"})
        view = self.links.preview({"mode": "create_new", "patient_id": other_id})
        other = self.links.confirm({"comparison": view["comparison"], "confirmed": True})["link_id"]
        peer = LinkedVisit(self.trial, other)
        self.assertNotEqual(self.db.active(other).ehr_patient, self.link.ehr_patient)
        self.channels["second"] = replace(self.grant, link=self.db.active(other))
        msg = dict(peer.final_notification(), message_type=WITHDRAW, payload=self.notice["payload"])
        self.changes.receive("second", msg)
        self.assertEqual(len(self.rows("SELECT * FROM mismatches")), 1)
        self.assertFalse(self.work())
        self.assertFalse(self.rows("SELECT * FROM facts WHERE guard IS NOT NULL"))
        self.changes.stage(peer, other, dict(case(SENT), subscriber_ref=other_id))
        self.receive()
        self.assertEqual(self.work()[0]["charge"], DRAFT)
        self.assertFalse(self.changes.work(other))
        self.changes.submit_simulated(peer, other, dict(case(SENT), subscriber_ref=other_id))
        with self.assertRaises(RegistryAccessDenied):
            self.changes.support(self.key, SENT, 1)
        with self.assertRaises(EhrRefusal):
            self.changes.receive("second", dict(msg, message_id=self.notice["message_id"]))
        self.assertFalse(self.changes.work(other))

    def test_link_ends_but_audited_line_provenance_survives_without_chart_access(self):
        self.submit()
        self.revoke()
        self.receive()
        self.restart()
        with patch.object(self.peer, "read_facts", side_effect=AssertionError("unexpected read")):
            refs = self.changes.support(self.key, SENT, 1)
        self.assertEqual(refs, [pointer("Condition", "-DX-1"), pointer("Encounter", ""), pointer()])
        with self.assertRaises(RegistryAccessDenied):
            self.changes.support(self.key, SENT, 2)
        with patch.object(self.trial, "grant", replace(self.trial.grant, active=False)):
            with self.assertRaises(RegistryAccessDenied):
                self.changes.support(self.key, SENT, 1)
        self.assertEqual(self.rows("SELECT charge,line,actor FROM traces"), [(SENT, 1, "registrar-1")])
        with patch.object(self.db, "trace_access", side_effect=RuntimeError("audit failure")):
            with self.assertRaises(RuntimeError):
                self.changes.support(self.key, SENT, 1)

    def test_racing_withdrawal_and_submission_never_leave_an_unreviewed_claim(self):
        self.stage()
        barrier = Barrier(2)

        def run(operation):
            journal = ClinicalJournal(self.trial.path, self.trial.tokens, self.channels)
            try:
                links = self.trial.service()
                links.journal = journal
                receiver = ClinicalChanges(links, schema=CLINICAL, now=lambda: self.now)
                barrier.wait(timeout=10)
                if operation == "withdraw":
                    return receiver.receive(CHANNEL, self.notice)
                other_trial = SimpleNamespace(links=journal, chart=self.trial.chart)
                try:
                    receiver.submit_simulated(LinkedVisit(other_trial, self.key), self.key, case())
                except ApiFault as error:
                    self.assertEqual(error.code, "action_held")
                    return "hold"
                return "review"
            finally:
                journal.db.close()

        with ThreadPoolExecutor(max_workers=2) as pool:
            result, event = pool.map(run, ["submit", "withdraw"])
        self.restart()
        item, = self.work()
        self.assertEqual(item["kind"], result)
        self.assertEqual(self.rows("SELECT event FROM effects"), [(event,)])
        self.assertEqual([len(rows) for rows in self.evidence()], [int(result == "review")] * 3)
