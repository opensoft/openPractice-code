"""EB-13 against the pinned clinical contract and synthetic openChart peer."""

from copy import deepcopy
from dataclasses import replace
import os
from types import SimpleNamespace
from unittest import TestCase, skipUnless
from unittest.mock import patch

from open_practice import mock_openchart as chart
from open_practice.billing import build_test_batch
from open_practice.clinical_handoff import ClinicalRefusal, read_final_visit
from open_practice.documentation import documentation_hold
from open_practice.tests.test_billing import FLU_SETTINGS, NOW, sample_flu_case


SCHEMA = os.getenv("RATIFIED_CLINICAL_FACTS_SCHEMA")
REF = "OC-MOCK-FLU-000001"


@skipUnless(SCHEMA, "requires the ratified clinical-facts schema")
class ClinicalHandoffTests(TestCase):
    def setUp(self):
        self.options = {"schema_path": SCHEMA, "billable_facts_supported": True}
        self.site = SimpleNamespace(conf={
            "open_practice_novitas_test": 1,
            "open_practice_mock_clinical_facts": self.options,
        })
        self.enterContext(patch.dict("sys.modules", frappe=self.site))
        self.peer = chart.MockClinicalPeer(REF, True)
        self.link = self.peer.active_billing_session().link

    def test_explicit_unsupported_capability_prevents_chart_read_and_export(self):
        case = sample_flu_case("60")
        self.options["billable_facts_supported"] = False
        with patch.object(chart, "read_mock_response", side_effect=AssertionError("unexpected chart read")):
            self.assertEqual(documentation_hold(REF, None)["status"], "unsupported")
            with self.assertRaises(ValueError):
                build_test_batch(FLU_SETTINGS, [case], control_number=1, now=NOW)
            self.assertEqual(chart.compare_mock_diagnoses(
                REF, case["subscriber_ref"], case["chart_revision"], ["Z23"],
            ), {"status": "unavailable", "current": []})

    def test_missing_malformed_or_unavailable_configuration_never_uses_static_facts(self):
        for invalid in (None, {}, {"schema_path": SCHEMA, "billable_facts_supported": 1},
                        {**self.options, "schema_path": SCHEMA + ".missing"},
                        {**self.options, "schema_path": __file__}):
            with self.subTest(setting=type(invalid).__name__):
                self.site.conf["open_practice_mock_clinical_facts"] = invalid
                self.assertEqual(documentation_hold(REF, None)["status"], "unavailable")

    def test_documented_procedure_reaches_billing_without_changing_837p_bytes(self):
        with patch.dict("sys.modules", frappe=SimpleNamespace(conf={})):
            original = build_test_batch(FLU_SETTINGS, [sample_flu_case("60")], control_number=1, now=NOW)
        facts = chart.read_mock_billing_facts(REF)
        self.assertEqual(facts.diagnoses, ("Z23",))
        self.assertEqual(facts.procedures, (("G0008", 1),))
        case = sample_flu_case("60")
        data = build_test_batch(FLU_SETTINGS, [case], control_number=1, now=NOW)
        self.assertEqual(data, original)
        self.assertIn(b"SV1*HC:G0008*25*UN*1***1~", data)
        self.assertIn(b"HI*ABK:Z23~", data)
        self.assertEqual(chart.compare_mock_diagnoses(
            REF, case["subscriber_ref"], case["chart_revision"], ["Z23"],
        ), {"status": "unchanged", "current": ["Z23"]})

    def receive(self):
        return read_final_visit(self.peer, self.link, REF, SCHEMA)

    def test_pointer_contains_no_clinical_fields_and_uses_only_the_linked_visit(self):
        notice = self.peer.final_notification()
        self.assertEqual(notice["payload"], {"resource_refs": [
            {"resource_type": "Encounter", "id": REF, "version": 1},
        ]})
        with patch.object(self.peer, "read_facts", wraps=self.peer.read_facts) as read:
            result = self.receive()
            read.assert_called_once_with(REF, purpose="billing")
        messages = [self.peer.capability(), notice, result]
        self.assertEqual(len({row["message_id"] for row in messages}), 3)
        self.assertEqual([row["message_type"] for row in messages], [
            "capability.result", "encounter.documentation_final", "facts.result",
        ])
        self.assertEqual(result["payload"]["procedures"][0]["encounter_ref"], REF)
        self.assertTrue(all(self.link.matches(m) for m in messages))

    def test_peer_purpose_and_exact_admission_precede_all_clinical_content(self):
        trusted = self.peer.active_billing_session()
        for reason, changes in (
            ("permission_denied", {"issuer": "other"}),
            ("permission_denied", {"purpose": "research"}),
            ("permission_denied", {"link": replace(self.link, link_id="foreign")}),
            ("schema_invalid", {"schema_sha256": "0" * 64}),
            ("schema_invalid", {"contract": "other"}),
            ("schema_invalid", {"version": "1.1"}),
            ("unsupported_major_version", {"version": "2.0"}),
        ):
            session = replace(trusted, **changes)
            with self.subTest(reason=reason), patch.object(self.peer, "active_billing_session", return_value=session), \
                    patch.object(self.peer, "capability") as capability:
                with self.assertRaises(ClinicalRefusal) as error:
                    self.receive()
                self.assertEqual(error.exception.code, reason)
                capability.assert_not_called()
        with self.assertRaises(ClinicalRefusal):
            self.peer.read_facts(REF, purpose="research")

    def test_revocation_before_or_during_the_read_discards_the_result(self):
        self.site.conf["open_practice_mock_inactive_links"] = [self.link.link_id]
        with patch.object(self.peer, "read_facts") as read:
            with self.assertRaises(ClinicalRefusal):
                self.receive()
            read.assert_not_called()
        self.site.conf["open_practice_mock_inactive_links"] = []
        initial = self.peer.read_facts

        def revoke(*args, **kwargs):
            result = initial(*args, **kwargs)
            self.site.conf["open_practice_mock_inactive_links"] = [self.link.link_id]
            return result

        with patch.object(self.peer, "read_facts", side_effect=revoke):
            with self.assertRaises(ClinicalRefusal):
                self.receive()

    def test_rejects_injected_fields_wrong_pointers_and_wrong_bindings_before_read(self):
        for method, path, value in (
            ("capability", ("payload", "billable_facts_supported"), "false"),
            ("capability", ("payload", "note"), "PRIVATE"),
            ("capability", ("message_id",), "PRIVATE"),
            ("capability", ("issued_at",), "2026-02-30T10:00:00Z"),
            ("capability", ("subject", "openpractice_patient", "namespace"), "other"),
            ("capability", ("link_id",), "f19bb367-4638-4b60-a0b2-006dfa1d8f03"),
            ("final_notification", ("contract_version",), "1.1"),
            ("final_notification", ("issuer",), "other"),
            ("final_notification", ("subject", "ehr_patient", "issuer"), "other"),
            ("final_notification", ("subject", "ehr_patient", "value"), "other"),
            ("final_notification", ("payload", "retraction_reason"), "withdrawn"),
            ("final_notification", ("payload", "conditions"), []),
            ("final_notification", ("payload", "resource_refs", 0, "resource_type"), "Condition"),
            ("final_notification", ("payload", "resource_refs", 0, "id"), "OC-MOCK-FLU-000002"),
            ("final_notification", ("payload", "resource_refs", 0, "version"), True),
            ("final_notification", ("payload", "resource_refs", 0, "note"), "PRIVATE"),
        ):
            message = getattr(self.peer, method)()
            target = message
            for key in path[:-1]:
                target = target[key]
            target[path[-1]] = value
            with self.subTest(path=path), patch.object(self.peer, method, return_value=message), \
                    patch.object(self.peer, "read_facts") as read:
                with self.assertRaises(ClinicalRefusal) as error:
                    self.receive()
                self.assertIn(str(error.exception), ("permission_denied", "schema_invalid"))
                read.assert_not_called()

    def test_procedure_and_diagnosis_must_belong_to_the_notified_signed_visit(self):
        good = self.peer.read_facts(REF, purpose="billing")
        for path, value in (
            (("subject", "openpractice_patient", "value"), "other"),
            (("contract_version",), "2.0"),
            (("payload", "encounter", "version"), 2),
            (("payload", "encounter", "id"), "other"),
            (("payload", "conditions", 0, "encounter_ref"), "other"),
            (("payload", "procedures", 0, "encounter_ref"), "other"),
            (("payload", "procedures", 0, "code", "display"), "PRIVATE"),
            (("payload", "procedures", 0, "code", "code"), "OTHER"),
            (("payload", "procedures", 0, "quantity"), 2),
            (("payload", "procedures", 0, "performer_ref"), "patient"),
            (("payload", "procedures"), []),
            (("payload", "documentation_final", "signer_ref"), "patient"),
            (("payload", "documentation_final", "final"), False),
            (("payload", "note"), "PRIVATE"),
        ):
            wrong = deepcopy(good)
            target = wrong
            for key in path[:-1]:
                target = target[key]
            target[path[-1]] = value
            with self.subTest(path=path), patch.object(chart.MockClinicalPeer, "read_facts", return_value=wrong):
                with self.assertRaises(ValueError) as error:
                    chart.read_mock_billing_facts(REF)
                self.assertNotIn("PRIVATE", str(error.exception))

    def test_no_billable_facts_is_distinct_from_unsupported_capability(self):
        response = chart.MockClinicalPeer(REF, False).read_facts(REF, purpose="billing")
        self.assertEqual(response["payload"], {"result": "no_billable_facts"})
        with patch.object(self.peer, "read_facts", return_value=response):
            self.assertEqual(self.receive()["payload"], response["payload"])
            response["payload"]["conditions"] = []
            with self.assertRaises(ClinicalRefusal):
                self.receive()

    def test_switching_procedure_sources_requires_review_in_both_directions(self):
        case = sample_flu_case("60")
        with patch.dict("sys.modules", frappe=SimpleNamespace(conf={})):
            previous = sample_flu_case("60")
            with self.assertRaisesRegex(ValueError, "handoff changed"):
                build_test_batch(FLU_SETTINGS, [case], control_number=1, now=NOW)
        self.assertNotEqual(case["chart_revision"], previous["chart_revision"])
        with self.assertRaisesRegex(ValueError, "handoff changed"):
            build_test_batch(FLU_SETTINGS, [previous], control_number=1, now=NOW)
        for existing in (case, previous):
            self.assertEqual(chart.compare_mock_diagnoses(
                REF, existing["subscriber_ref"], existing["chart_revision"], ["Z23"],
            )["status"], "unchanged")

    def test_inactive_or_unsupported_peer_cannot_publish_a_final_notification(self):
        self.site.conf["open_practice_mock_inactive_links"] = [self.link.link_id]
        with self.assertRaises(ClinicalRefusal):
            self.peer.final_notification()
        self.site.conf["open_practice_mock_inactive_links"] = []
        with self.assertRaises(ValueError):
            chart.MockClinicalPeer(REF, False).final_notification()

    def test_malformed_chart_body_is_held_without_exposing_it(self):
        for message in (None, {}, {"payload": "PRIVATE"}, {"payload": {"result": "facts", "documentation_final": 2}}):
            with self.subTest(body=type(message).__name__), patch.object(chart, "read_mock_response", return_value=message):
                self.assertEqual(documentation_hold(REF, None)["status"], "unavailable")

    def test_missing_wire_procedure_is_never_recreated_from_the_booking(self):
        response = chart.read_mock_response(REF)
        response["payload"].pop("procedures")
        with patch.object(chart, "read_mock_response", return_value=response):
            with self.assertRaises(ClinicalRefusal):
                chart.read_mock_billing_facts(REF)
