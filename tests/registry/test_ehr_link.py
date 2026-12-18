"""Isolated openPractice to openChart patient link contract checks."""

from concurrent.futures import ThreadPoolExecutor
from copy import copy, deepcopy
from dataclasses import replace
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from unittest import TestCase, skipUnless
from unittest.mock import patch

from open_practice.ehr_contract import EhrRefusal
from open_practice.registry.context import RegistryAccessDenied
from open_practice.registry.ehr_link import RevisionRejected
from open_practice.registry.transport import ApiFault
from open_practice.clinical_handoff import read_final_visit
from ehr_link_fixture import ChartDouble, LinkedVisit, LinkJournal, LinkTrial


SCHEMA = os.getenv("RATIFIED_PATIENT_LINK_SCHEMA")


@skipUnless(SCHEMA, "requires the ratified patient-link schema")
class ExplicitLinkTests(TestCase):
    def setUp(self):
        self.directory = self.enterContext(TemporaryDirectory())
        self.trial = LinkTrial(Path(self.directory), SCHEMA)
        self.addCleanup(self.trial.close)
        self.peer = self.trial.chart
        self.service = self.trial.service()
        self.selection = {"mode": "link_existing", "patient_id": "patient-1", "ehr_patient_id": "OC-1"}

    def preview(self):
        return self.service.preview(self.selection)

    def confirm(self, preview):
        return self.service.confirm({"comparison": preview["comparison"], "confirmed": True})

    def test_matching_demographics_alone_never_issue_a_request(self):
        view = self.preview()
        self.assertEqual(view["practice"], view["ehr"])
        self.assertEqual(set(view["practice"]), {"name", "birth_date", "administrative_sex"})
        self.assertEqual(self.trial.links.rows(), [])
        self.assertEqual(self.peer.requests, [])
        for value in (None, 1, "true", False):
            with self.assertRaises(ApiFault):
                self.service.confirm({"comparison": view["comparison"], "confirmed": value})
        for forbidden in ("confirmed_by", "ehr_patient_id", "mode", "patient_id", "link_id", "snapshot"):
            with self.assertRaises(ApiFault):
                self.service.confirm({"comparison": view["comparison"], "confirmed": True, forbidden: "tampered"})
        self.assertEqual(self.peer.requests, [])

    def test_confirmed_existing_link_is_reciprocal_durable_and_idempotent(self):
        before = deepcopy(self.trial.patients), deepcopy(self.peer.patients)
        view = self.preview()
        receipt = self.confirm(view)
        self.assertEqual(receipt["status"], "active")
        self.assertEqual(receipt, self.confirm(view))
        request, = self.peer.requests
        self.assertEqual(request["payload"]["confirmed_by"], self.trial.grant.roster_id)
        self.assertEqual(set(request["payload"]["snapshot"]), {
            "legal_name", "birth_date", "administrative_sex", "administrative_status",
        })
        self.assertEqual(request["payload"]["demographic_version"], 1)
        self.assertEqual(before, (self.trial.patients, self.peer.patients))
        self.trial.reopen()
        self.service = self.trial.service()
        self.assertEqual(receipt, self.confirm(view))
        row, = self.trial.links.rows()
        self.assertEqual(row["actor"], self.trial.grant.roster_id)
        self.assertEqual(row["link_id"], request["link_id"])
        self.assertEqual(row["state"], "active")
        self.assertTrue(row["confirmed_at"])
        link = self.trial.links.active(receipt["link_id"])
        self.assertEqual(link.practice_patient, ("practice-test", "openpractice", "patient-1"))
        self.assertEqual(link.ehr_patient, ("chart-test", "openchart", "OC-1"))
        self.assertEqual(self.peer.links[link.link_id], link)
        self.assertNotIn(view["practice"]["name"], str(row))
        self.assertNotIn(view["practice"]["birth_date"], str(row))

    def test_two_sites_can_reuse_one_local_identifier(self):
        first = self.confirm(self.preview())
        other = ChartDouble("chart-second", SCHEMA)
        self.service = self.trial.service(other)
        second = self.confirm(self.preview())
        one, two = (self.trial.links.active(r["link_id"]) for r in (first, second))
        self.assertNotEqual(one.link_id, two.link_id)
        self.assertEqual(one.practice_patient, two.practice_patient)
        self.assertEqual(one.ehr_patient[1:], two.ehr_patient[1:])
        self.assertNotEqual(one.ehr_patient[0], two.ehr_patient[0])

    def test_create_new_explicitly_creates_one_clinical_record(self):
        request = {"patient_id": "patient-1", "mode": "create_new"}
        with self.assertRaises(ApiFault):
            self.service.preview({**request, "ehr_patient_id": "OC-1"})
        view = self.service.preview(request)
        self.assertIsNone(view["ehr"])
        count = len(self.peer.patients)
        result = self.confirm(view)
        self.assertEqual(self.confirm(view), result)
        self.assertEqual(len(self.peer.patients), count + 1)
        self.assertEqual(result["status"], "active")
        sent, = self.peer.requests
        self.assertNotIn("confirmed_by", sent["payload"])
        self.assertNotIn("ehr_patient", sent["subject"])
        linked = self.trial.links.active(result["link_id"])
        self.assertNotEqual(linked.ehr_patient[2], "OC-1")
        self.assertEqual(self.peer.patients[linked.ehr_patient[2]]["name"], view["practice"]["name"])

    def test_equal_name_after_normalization_still_needs_a_signer(self):
        self.peer.patients["OC-1"]["name"] = "  synthetic-ＡNA     SYNTHETIC-Mari\u0301a   Synthetic-EXAMPLE "
        view = self.preview()
        self.assertNotEqual(view["practice"], view["ehr"])
        self.assertEqual(self.peer.requests, [])
        self.assertEqual(self.confirm(view)["status"], "active")

    def test_single_name_and_patient_reported_text_use_the_wire_projection(self):
        self.trial.patients["patient-1"].update(
            legal_name={"single": "Synthetic-River"}, pronouns="they", gender_identity="Example",
        )
        self.peer.patients["OC-1"]["name"] = "Synthetic-River"
        self.assertEqual(self.confirm(self.preview())["status"], "active")
        snapshot = self.peer.requests[0]["payload"]["snapshot"]
        self.assertEqual(snapshot["legal_name"], {"given": ["Synthetic-River"]})
        self.assertEqual(snapshot["pronouns"], {"text": "they"})
        self.assertEqual(snapshot["gender_identity"], {"text": "Example"})

    def test_confirmation_belongs_to_current_authorized_human_at_selected_site(self):
        view = self.preview()
        grant = self.trial.grant
        for change in (
            {"active": False}, {"actor_kind": "agent"}, {"user_id": "other"},
            {"capabilities": frozenset({"patient.read"})}, {"capabilities": frozenset({"patient.ehr.link"})},
            {"practice_id": "other"}, {"office_ids": frozenset({"other"})},
        ):
            with self.subTest(change=change), self.assertRaises(RegistryAccessDenied):
                self.trial.grant = replace(grant, **change)
                self.confirm(view)
        for change in ({"roster_id": "other"}, {"party_id": "other"}, {"role": "other"}):
            with self.subTest(change=change), self.assertRaises(ApiFault):
                self.trial.grant = replace(grant, **change)
                self.confirm(view)
        self.trial.grant = grant
        self.service = self.trial.service(ChartDouble("other", SCHEMA))
        with self.assertRaises(ApiFault):
            self.confirm(view)
        self.assertEqual(self.service.peer.requests, [])
        self.assertEqual(self.peer.requests, [])

    def test_tamper_expiry_and_changed_patient_scope_fail_closed(self):
        view = self.preview()
        with self.assertRaises(ApiFault):
            self.confirm({"comparison": "!" + view["comparison"][1:]})
        with patch("cryptography.fernet.time.time", return_value=4000000000), self.assertRaises(ApiFault):
            self.confirm(view)
        for field in ("practice_id", "office_id", "patient_id", "active"):
            with patch.dict(self.trial.patients["patient-1"], {field: "other"}), self.assertRaises(RegistryAccessDenied):
                self.confirm(view)
        self.assertEqual(self.peer.requests, [])

    def test_recompare_after_any_source_or_target_change(self):
        view = self.preview()
        for record, key in (
            (self.trial.patients["patient-1"], "revision"), (self.peer.patients["OC-1"], "revision"),
            (self.trial.patients["patient-1"], "birth_date"), (self.peer.patients["OC-1"], "birth_date"),
        ):
            with patch.dict(record, {key: "2001-01-01"}), self.assertRaisesRegex(ApiFault, "refresh_search"):
                self.confirm(view)
        self.trial.version += 1
        with self.assertRaisesRegex(ApiFault, "refresh_search"):
            self.confirm(view)
        self.assertEqual(self.peer.requests, [])

    def test_peer_compares_the_selected_revision_at_the_actual_write(self):
        view = self.preview()
        exchange = self.peer.exchange

        def race(message, **kwargs):
            self.peer.patients["OC-1"]["revision"] = "rev-2"
            return exchange(message, **kwargs)

        with patch.object(self.peer, "exchange", race), self.assertRaisesRegex(ApiFault, "refresh_search"):
            self.confirm(view)
        self.assertFalse(self.trial.links.rows() or self.peer.links)
        original, = self.peer.replies
        self.trial.reopen()
        self.service = self.trial.service()
        with patch.dict(self.peer.patients["OC-1"], revision="rev-1"):
            with self.assertRaisesRegex(ApiFault, "refresh_search"):
                self.confirm(view)
            with self.assertRaises(RevisionRejected):
                exchange(self.peer.replies[original][0], if_match="rev-1")
        self.assertEqual(self.confirm(self.preview())["status"], "active")
        sent, = self.peer.requests
        self.assertNotEqual(original, sent["message_id"])

    def test_uncorrelated_or_generic_failure_does_not_release_the_approval(self):
        view = self.preview()
        def wrong_link(message, **kwargs):
            raise RevisionRejected("unrelated", message["message_id"])

        def wrong_message(message, **kwargs):
            raise RevisionRejected(message["link_id"], "unrelated")

        for error, expected in (
            (ApiFault(409, "refresh_search"), ApiFault),
            (wrong_link, EhrRefusal), (wrong_message, EhrRefusal),
        ):
            with patch.object(self.peer, "exchange", side_effect=error), self.assertRaises(expected):
                self.confirm(view)
            with patch.dict(self.peer.patients["OC-1"], revision="rev-2"):
                with self.assertRaisesRegex(EhrRefusal, "version_content_conflict"):
                    self.preview()
        self.assertEqual(self.confirm(self.preview())["status"], "active")

    def test_create_new_does_not_accept_revision_rejection(self):
        view = self.service.preview({"mode": "create_new", "patient_id": "patient-1"})

        def invalid(message, **kwargs):
            raise RevisionRejected(message["link_id"], message["message_id"])

        with patch.object(self.peer, "exchange", invalid), self.assertRaises(EhrRefusal):
            self.confirm(view)
        link_id, = self.trial.links.db.execute("SELECT link_id FROM approvals").fetchone()
        self.assertEqual(self.confirm(view), {"link_id": link_id, "status": "active"})

    def test_schema_drift_unavailable_schema_and_unauthorized_channel_stop_before_send(self):
        view = self.preview()
        path = Path(self.directory) / "link.json"
        self.service.schema_path = path
        with self.assertRaisesRegex(EhrRefusal, "schema_invalid"):
            self.confirm(view)
        path.write_bytes(Path(SCHEMA).read_bytes() + b" ")
        with self.assertRaisesRegex(EhrRefusal, "schema_invalid"):
            self.confirm(view)
        self.service.schema_path = SCHEMA
        original = self.peer.access("patient-1")
        for field, value in (
            ("role", "System Manager"), ("subject", "other"), ("purpose", "billing"),
            ("route", replace(original.route, office_id="other")), ("contract", "unknown"),
            ("version", "2.0"), ("version", "1.1"), ("digest", "a" * 64),
        ):
            changed = replace(original, **{field: value})
            with patch.object(self.peer, "access", return_value=changed), self.assertRaises(EhrRefusal):
                self.confirm(view)
        self.assertFalse(self.peer.requests or self.trial.links.rows())

    def test_result_requires_exact_correlation_issuer_references_and_applied_version(self):
        view = self.preview()
        exchange = self.peer.exchange

        def changed(message, **kwargs):
            reply = exchange(message, **kwargs)
            node = reply
            for part in path[:-1]:
                node = node[part]
            node[path[-1]] = wrong
            return reply

        for path, wrong in (
            (("correlation_id",), "3c849029-4f43-4364-9d65-b3386c264a3f"),
            (("link_id",), "3c849029-4f43-4364-9d65-b3386c264a3f"),
            (("issuer",), "other"), (("contract_version",), "1.1"), (("issued_at",), "not-a-date"),
            (("subject", "openpractice_patient", "value"), "other"),
            (("subject", "ehr_patient", "value"), "OC-2"),
            (("subject", "ehr_patient", "issuer"), "other"),
            (("payload", "applied_version"), 2), (("payload", "result"), "identity_review"),
            (("payload", "unexpected"), "discard"),
        ):
            with self.subTest(path=path), patch.object(self.peer, "exchange", changed), self.assertRaises(EhrRefusal):
                self.confirm(view)
            self.assertEqual(self.trial.links.rows(), [])
        self.assertEqual(self.confirm(view)["status"], "active")
        self.assertEqual(len(self.peer.requests), 1)

    def lose_reply(self, view):
        exchange = self.peer.exchange

        def lost(message, **kwargs):
            exchange(message, **kwargs)
            raise TimeoutError()

        with patch.object(self.peer, "exchange", lost), self.assertRaises(TimeoutError):
            self.confirm(view)

    def test_fresh_comparison_recovers_the_original_approval_after_lost_reply(self):
        selection = {"mode": "create_new", "patient_id": "patient-1"}
        original = self.service.preview(selection)
        self.lose_reply(original)
        sent, = self.peer.requests
        self.trial.reopen()
        self.service = self.trial.service()
        with patch("cryptography.fernet.time.time", return_value=4000000000):
            with self.assertRaisesRegex(ApiFault, "refresh_search"):
                self.confirm(original)
            fresh = self.service.preview(selection)
            self.assertEqual(len(self.peer.requests), 1)
            with patch.object(self.peer, "exchange", wraps=self.peer.exchange) as dispatch:
                result = self.confirm(fresh)
                self.assertEqual(dispatch.call_args.args[0], sent)
            self.assertEqual(result, {"link_id": sent["link_id"], "status": "active"})
            self.assertEqual(self.confirm(fresh), result)
        self.assertEqual(len(self.peer.patients), 2)
        self.assertEqual(len(self.peer.requests), 1)
        self.assertEqual(self.trial.links.db.execute("SELECT COUNT(*) FROM approvals").fetchone()[0], 1)

    def test_existing_link_reconfirmation_preserves_the_exact_request_and_signer(self):
        self.lose_reply(self.preview())
        sent, = self.peer.requests
        self.trial.reopen()
        self.service = self.trial.service()
        fresh = self.preview()
        with self.assertRaises(ApiFault):
            self.service.confirm({"comparison": fresh["comparison"], "confirmed": False})
        self.assertFalse(self.trial.links.rows())
        with patch.object(self.peer, "exchange", wraps=self.peer.exchange) as dispatch:
            self.assertEqual(self.confirm(fresh), {"link_id": sent["link_id"], "status": "active"})
            dispatch.assert_called_once_with(sent, if_match="rev-1")
        row, = self.trial.links.rows()
        self.assertEqual((row["actor"], row["message_id"]), (sent["payload"]["confirmed_by"], sent["message_id"]))
        pending = dict(self.trial.links.db.execute("SELECT * FROM link_attempts").fetchone())
        for value in (fresh["practice"]["name"], fresh["practice"]["birth_date"], "snapshot"):
            self.assertNotIn(value, str(pending))

    def test_unknown_outcome_cannot_be_replaced_after_a_material_change(self):
        self.lose_reply(self.preview())
        grant = self.trial.grant
        for change in (
            patch.dict(self.trial.patients["patient-1"], revision="revision-b"),
            patch.dict(self.peer.patients["OC-1"], revision="rev-2"),
            patch.object(self.trial, "version", 2),
            patch.object(self.trial, "grant", replace(grant, roster_id="registrar-2")),
            patch.object(self.trial, "grant", replace(grant, party_id="staff-2")),
        ):
            with change, self.assertRaisesRegex(EhrRefusal, "version_content_conflict"):
                self.preview()
        with self.assertRaisesRegex(EhrRefusal, "version_content_conflict"):
            self.service.preview({"mode": "create_new", "patient_id": "patient-1"})
        self.assertEqual(len(self.peer.requests), 1)
        self.assertFalse(self.trial.links.rows())
        self.assertIsNone(LinkedVisit(self.trial, self.peer.requests[0]["link_id"]).active_billing_session())

    def test_other_peer_and_patient_remain_independent_after_timeout(self):
        self.lose_reply(self.preview())
        other = self.trial.service(ChartDouble("chart-second", SCHEMA))
        view = other.preview(self.selection)
        self.assertEqual(other.confirm({"comparison": view["comparison"], "confirmed": True})["status"], "active")
        self.trial.patients["patient-2"] = {**self.trial.patients["patient-1"], "patient_id": "patient-2"}
        view = self.service.preview({"mode": "create_new", "patient_id": "patient-2"})
        self.assertEqual(self.confirm(view)["status"], "active")
        self.assertEqual(self.confirm(self.preview())["link_id"], self.peer.requests[0]["link_id"])

    def test_comparisons_opened_together_cannot_dispatch_two_requests(self):
        first, stale = self.preview(), self.preview()
        self.lose_reply(first)
        with self.assertRaisesRegex(ApiFault, "refresh_search"):
            self.confirm(stale)
        retry = self.preview()
        receipt = self.confirm(first)
        self.assertEqual(self.confirm(retry), receipt)
        with self.assertRaisesRegex(ApiFault, "refresh_search"):
            self.confirm(stale)
        self.assertEqual(len(self.peer.requests), 1)

    def test_simultaneous_reconfirmation_reaches_one_peer_commit(self):
        selection = {"mode": "create_new", "patient_id": "patient-1"}
        first = self.service.preview(selection)
        decided, retrying = Event(), Event()
        decision, lock = self.peer._decision, self.peer.exchange_lock

        def pause_first(*args):
            result = decision(*args)
            decided.set()
            self.assertTrue(retrying.wait(10))
            return result

        class ObservedLock:
            def __enter__(self):
                if not lock.acquire(blocking=False):
                    retrying.set()
                    if not lock.acquire(timeout=10):
                        raise TimeoutError()

            def __exit__(self, *_):
                lock.release()

        def confirm_in_worker():
            other = copy(self.trial)
            other.links = LinkJournal(other.path)
            try:
                return other.service().confirm({"comparison": first["comparison"], "confirmed": True})
            finally:
                other.close()

        with patch.object(self.peer, "_decision", pause_first), patch.object(self.peer, "exchange_lock", ObservedLock()):
            with ThreadPoolExecutor(max_workers=1) as pool:
                future = pool.submit(confirm_in_worker)
                self.assertTrue(decided.wait(10))
                result = self.confirm(self.service.preview(selection))
                self.assertEqual(future.result(timeout=10), result)
        self.assertEqual(result["status"], "active")
        self.assertEqual(len(self.peer.requests), 1)
        self.assertEqual(len(self.peer.patients), 2)
        self.assertEqual(len(self.trial.links.rows()), 1)

    def test_unrecoverable_legacy_approval_cannot_be_silently_replaced(self):
        self.lose_reply(self.preview())
        self.trial.links.db.execute("DROP TABLE link_attempts")
        self.trial.reopen()
        self.service = self.trial.service()
        with self.assertRaisesRegex(EhrRefusal, "version_content_conflict"):
            self.preview()
        self.assertEqual(len(self.peer.requests), 1)

    def test_lost_reply_leaves_signed_approval_and_reuses_original_request_on_retry(self):
        view = self.service.preview({"mode": "create_new", "patient_id": "patient-1"})
        self.lose_reply(view)
        self.trial.reopen()
        self.service = self.trial.service()
        self.assertEqual(self.trial.links.rows(), [])
        approval, = self.trial.links.db.execute("SELECT actor, link_id FROM approvals")
        self.assertEqual(approval["actor"], self.trial.grant.roster_id)
        self.assertEqual(self.confirm(view), {"link_id": approval["link_id"], "status": "active"})
        self.assertEqual(len(self.peer.patients), 2)
        self.assertEqual(len(self.peer.requests), 1)

    def test_disagreement_or_missing_dob_opens_review_without_replacing_either_record(self):
        for field, value, reason in (
            ("birth_date", None, "date_of_birth_empty"),
            ("name", "Another Person", "demographics_disagree"),
            ("birth_date", "1990-04-08", "demographics_disagree"),
        ):
            patient = f"patient-{len(self.peer.requests) + 1}"
            self.trial.patients[patient] = dict(self.trial.patients["patient-1"], patient_id=patient)
            self.selection["patient_id"] = patient
            with patch.dict(self.peer.patients["OC-1"], {field: value}):
                before = deepcopy(self.peer.patients), deepcopy(self.trial.patients)
                result = self.confirm(self.preview())
                self.assertEqual(result["status"], "identity_review")
                self.assertIsNone(self.trial.links.active(result["link_id"]))
                self.assertEqual(self.trial.links.rows()[-1]["reason"], reason)
                before_calls = len(self.peer.requests)
                with self.assertRaisesRegex(ApiFault, "action_held"):
                    self.preview()
                self.assertEqual(len(self.peer.requests), before_calls)
                self.assertEqual(before, (self.peer.patients, self.trial.patients))
        self.assertFalse(self.peer.links)

    def test_duplicate_target_is_held_for_the_side_that_detects_it(self):
        initial = self.confirm(self.preview())
        for resolver in ("ehr", "openpractice"):
            patient = f"patient-{resolver}"
            self.trial.patients[patient] = dict(self.trial.patients["patient-1"], patient_id=patient)
            self.selection["patient_id"] = patient
            if resolver == "openpractice":
                self.service = self.trial.service(ChartDouble("chart-test", SCHEMA))
            result = self.confirm(self.preview())
            self.assertEqual(result["status"], "identity_review")
            row = self.trial.links.rows()[-1]
            self.assertEqual(row["resolver"], resolver)
            self.assertEqual(row["reason"], "second_active_link_same_issuer")
            self.assertIsNone(self.trial.links.active(result["link_id"]))
            self.assertEqual(self.trial.links.active(initial["link_id"]).practice_patient[2], "patient-1")

    def test_access_revoked_during_exchange_blocks_activation(self):
        exchange = self.peer.exchange

        def revoke(message, **kwargs):
            result = exchange(message, **kwargs)
            self.trial.grant = replace(self.trial.grant, active=False)
            return result

        with patch.object(self.peer, "exchange", revoke), self.assertRaises(RegistryAccessDenied):
            self.confirm(self.preview())
        self.assertEqual(self.trial.links.rows(), [])

    @skipUnless(os.getenv("RATIFIED_CLINICAL_FACTS_SCHEMA"), "requires the clinical facts schema")
    def test_signed_visit_requires_the_confirmed_link_on_both_sides(self):
        schema = os.environ["RATIFIED_CLINICAL_FACTS_SCHEMA"]
        receipt = self.confirm(self.preview())
        link = self.trial.links.active(receipt["link_id"])
        visit = LinkedVisit(self.trial, link.link_id)
        with patch("open_practice.mock_openchart._test_config", return_value={"open_practice_mock_clinical_facts": {}}):
            facts = read_final_visit(visit, link, visit.encounter_ref, schema)
        self.assertTrue(link.matches(facts))
        self.assertEqual(facts["payload"]["procedures"][0]["code"]["code"], "G0008")
        self.assertEqual(facts["payload"]["conditions"][0]["code"]["code"], "Z23")
        self.peer.links.clear()
        with self.assertRaisesRegex(EhrRefusal, "permission_denied"):
            read_final_visit(visit, link, visit.encounter_ref, schema)

    def test_replaying_a_saved_receipt_requires_current_patient_access(self):
        view = self.preview()
        self.confirm(view)
        self.trial.patients["patient-1"]["office_id"] = "other"
        with self.assertRaises(RegistryAccessDenied):
            self.confirm(view)
        self.assertEqual(len(self.peer.requests), 1)

    def test_blank_or_colliding_deployment_issuers_are_not_admitted(self):
        for issuer in ("", "    ", self.peer.route.practice_issuer):
            with self.subTest(issuer=issuer), self.assertRaises(EhrRefusal):
                ChartDouble(issuer, SCHEMA)
        self.assertFalse(self.peer.requests)

    def test_changed_patient_while_awaiting_reply_never_activates_billing(self):
        exchange = self.peer.exchange

        def edit(message, **kwargs):
            result = exchange(message, **kwargs)
            self.trial.patients["patient-1"]["revision"] = "revision-b"
            return result

        with patch.object(self.peer, "exchange", edit), self.assertRaisesRegex(ApiFault, "refresh_search"):
            self.confirm(self.preview())
        self.assertEqual(self.trial.links.rows(), [])
        self.assertIsNone(LinkedVisit(self.trial, self.peer.requests[0]["link_id"]).active_billing_session())

    def test_invalid_outbound_snapshot_cannot_create_an_approval_or_send(self):
        # The registry permits up to 140 characters. The link contract permits 128.
        self.trial.patients["patient-1"]["preferred_name"] = "a" * 129
        with self.assertRaisesRegex(EhrRefusal, "schema_invalid"):
            self.confirm(self.preview())
        self.assertFalse(self.trial.links.db.execute("SELECT 1 FROM approvals").fetchone())
        self.assertFalse(self.peer.requests)
