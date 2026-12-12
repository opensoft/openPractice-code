"""EB-17 and EB-20. Synthetic staff entries and frozen Part B test files."""

from copy import deepcopy
from datetime import datetime, timezone
from hashlib import sha256
import json
import os
from types import SimpleNamespace
from unittest import TestCase, skipUnless
from unittest.mock import patch

from open_practice import billing, manual_charge as manual, mock_openchart as chart
from open_practice.frozen_837p import freeze_837p, render_frozen_837p, submitted_diagnoses
from open_practice.tests.test_billing import FLU_SETTINGS, NOW, sample_flu_case


SCHEMA = os.getenv("RATIFIED_CLINICAL_FACTS_SCHEMA")
REF = "OC-MOCK-FLU-000001"
ACTOR = "biller@example.invalid"
AT = datetime(2026, 11, 26, 15, 30, tzinfo=timezone.utc)
UNLINKED = {"open_practice_novitas_test": 1, "open_practice_manual_charge_entry": "unlinked"}


def manual_case(visit="SB-0001", number=1):
    return {
        "name": f"OPC-{number:09d}", "charge_source": "Manual",
        "manual_visit_ref": visit, "subscriber_ref": f"BILLING-TEST-{number:06d}",
        "service_date": "2026-11-20", "place_of_service": "60",
        "manual_diagnoses": "Z23", "manual_final": 1, "coverage_verified": 1,
        "charges": [{"procedure_code": "G0008", "charge": 25, "units": 1, "diagnosis_pointers": "1"}],
    }


class ManualChargeTests(TestCase):
    def setUp(self):
        self.config = dict(UNLINKED)
        self.enterContext(patch.dict("sys.modules", frappe=SimpleNamespace(conf=self.config)))
        self.case = manual_case()
        self.opts = {"control_number": 17, "now": NOW}

    def link(self):
        self.config.update(open_practice_manual_charge_entry="linked", open_practice_mock_clinical_facts={
            "schema_path": SCHEMA, "billable_facts_supported": False,
        })
        self.case.update(manual_visit_ref=REF, chart_encounter_ref=REF)
        return self.config["open_practice_mock_clinical_facts"]

    def approve(self):
        reason = manual.eligibility(self.case, self.config)
        self.case.update(manual_reason=reason, manual_actor=ACTOR, manual_at=AT.isoformat())
        entry = manual.capture(self.case)
        self.case.update(manual_digest=entry.digest, docstatus=1)
        return manual.approved(self.case)

    def prepare(self, entry):
        return billing.prepare_test_batch(FLU_SETTINGS, [self.case],
                                          manual_entries={self.case["name"]: entry}, **self.opts)

    def test_no_chart_superbill_freezes_and_reconstructs_without_clinical_facts(self):
        with patch.object(billing, "read_mock_billing_facts", side_effect=AssertionError("chart read")), \
                patch.object(manual.mock_openchart.MockClinicalPeer, "capability", side_effect=AssertionError("chart probe")):
            entry = self.approve()
            self.assertEqual(entry.reason, "no_linked_ehr")
            self.assertEqual((entry.actor, entry.at), (ACTOR, AT.isoformat()))
            self.assertFalse(self.case.get("chart_revision") or self.case.get("chart_encounter_ref"))
            data = self.prepare(entry)
            redacted, restricted = freeze_837p(data, **self.opts)
            original = render_frozen_837p(redacted, restricted)
            billing.validate_test_batch(original)
            self.assertIn(b"SV1*HC:G0008*25*UN*1***1~", original)
            self.assertEqual(submitted_diagnoses(original, self.case["name"]), ["Z23"])
            for private in ("Z23", "G0008", ACTOR, "SB-0001", self.case["subscriber_ref"]):
                self.assertNotIn(private, json.dumps(redacted))
            self.case.update(manual_diagnoses="I10", subscriber_ref="BILLING-TEST-000009")
            with patch("claimlab.x837p.build_segments", side_effect=AssertionError("live exporter")):
                rebuilt = render_frozen_837p(redacted, restricted)
            self.assertEqual(rebuilt, original)
            self.assertEqual(sha256(rebuilt).digest(), sha256(original).digest())

    def test_manual_marker_and_client_provenance_alone_cannot_enable_export(self):
        entry = self.approve()
        with self.assertRaises(ValueError):
            billing.prepare_test_batch(FLU_SETTINGS, [self.case], **self.opts)
        with self.assertRaises(ValueError):
            self.prepare(vars(entry))
        self.case["docstatus"] = 0
        with self.assertRaises(ValueError):
            manual.approved(self.case)

    def test_entry_binds_visit_subscriber_service_codes_staff_and_reason(self):
        entry = self.approve()
        for field, wrong in (("name", "OPC-000000002"), ("subscriber_ref", "BILLING-TEST-000002"),
                             ("service_date", "2026-11-19"), ("manual_visit_ref", "SB-0002"),
                             ("manual_actor", "other"), ("manual_at", "2026-11-27T09:10:00+00:00"),
                             ("manual_reason", "capability_unsupported"), ("manual_final", 0),
                             ("manual_diagnoses", "I10"), ("chart_revision", "not-a-signed-chart"),
                             ("manual_digest", "a" * 64), ("charge_source", "Chart"),
                             ("charges", [{**self.case["charges"][0], "charge": 19}])):
            with self.subTest(field=field), patch.dict(self.case, {field: wrong}), self.assertRaises(ValueError):
                self.prepare(entry)

    def test_source_cannot_be_guessed_from_missing_configuration_or_an_outage(self):
        for conf in ({}, {"open_practice_novitas_test": 1}, {**UNLINKED, "open_practice_novitas_test": 0},
                     {**UNLINKED, "open_practice_mock_clinical_facts": {}},
                     {**UNLINKED, "open_practice_mock_inactive_links": ["revoked"]},
                     {**UNLINKED, "open_practice_manual_charge_entry": "linked"}):
            with self.subTest(keys=list(conf)), self.assertRaises(ValueError):
                manual.eligibility(self.case, conf)

    def test_requires_final_clinician_documentation_and_ranked_codes(self):
        for field, wrong in (("manual_final", 0), ("manual_final", "1"), ("manual_visit_ref", ""),
                             ("manual_diagnoses", ""), ("manual_diagnoses", "Z23,"),
                             ("manual_diagnoses", "E11.9,E119"), ("manual_diagnoses", "text note"),
                             ("manual_diagnoses", "Z23~SE*1"), ("service_date", "2026-02-30")):
            with self.subTest(field=field), patch.dict(self.case, {field: wrong}), self.assertRaises(ValueError):
                self.approve()
        self.case.update(place_of_service="11", manual_diagnoses="e11.9, I10",
                         charges=[{"procedure_code": "99213", "charge": "20.00", "units": 1,
                                   "diagnosis_pointers": "1,2"}])
        claim = self.prepare(self.approve())["claims"][0]["claim"]
        self.assertEqual(claim["diagnoses"], ["E11.9", "I10"])

    def test_existing_charge_coverage_and_flu_controls_apply_to_manual_input(self):
        for field, wrong in (("coverage_verified", 0), ("service_date", "2027-02-01"),
                             ("service_date", "1949-12-31"), ("place_of_service", "11"),
                             ("manual_diagnoses", "I10"), ("registry_binding_sha256", "bad"),
                             ("synthetic_roster_sha256", "bad")):
            with self.subTest(field=field), patch.dict(self.case, {field: wrong}), self.assertRaises(ValueError):
                self.prepare(self.approve())
        for field, wrong in (("units", 2), ("charge", -1), ("diagnosis_pointers", "2"),
                             ("diagnosis_pointers", "1,1"), ("procedure_code", "99213")):
            with self.subTest(field=field), patch.dict(self.case["charges"][0], {field: wrong}), \
                    self.assertRaises(ValueError):
                self.prepare(self.approve())

    @skipUnless(SCHEMA, "requires the clinical-facts contract")
    def test_capability_change_routes_new_cases_to_chart_and_keeps_old_manual(self):
        options = self.link()
        with patch.object(manual.mock_openchart.MockClinicalPeer, "read_facts", side_effect=AssertionError("no clinical read")), \
                patch.object(manual.mock_openchart.MockClinicalPeer, "final_notification", side_effect=AssertionError("no notification")):
            old = self.approve()
            self.assertEqual(old.reason, "capability_unsupported")
        saved = deepcopy(self.case)
        options["billable_facts_supported"] = True
        with self.assertRaises(ValueError):
            manual.eligibility(self.case, self.config)
        self.assertEqual(manual.approved(self.case), old)
        self.prepare(old)
        self.assertEqual(self.case, saved)
        with patch.object(chart, "read_mock_response", wraps=chart.read_mock_response) as read:
            signed = sample_flu_case("60")
            billing.build_test_batch(FLU_SETTINGS, [signed], **self.opts)
            self.assertTrue(read.called)

    @skipUnless(SCHEMA, "requires the clinical-facts contract")
    def test_link_mismatch_revocation_unsigned_timeout_and_invalid_capability_stay_blocked(self):
        options = self.link()
        link = manual.mock_openchart.MockClinicalPeer(REF, False).active_billing_session().link
        for field, wrong in (("subscriber_ref", "BILLING-TEST-000002"), ("service_date", "2026-11-19"),
                             ("chart_encounter_ref", None)):
            with patch.dict(self.case, {field: wrong}), self.assertRaises(ValueError):
                self.approve()
        for key, value in (("open_practice_mock_unsigned_encounters", [REF]),
                           ("open_practice_mock_inactive_links", [link.link_id])):
            with patch.dict(self.config, {key: value}), self.assertRaises(ValueError):
                self.approve()
        for fault in (TimeoutError("test"), ValueError("bad response")):
            with patch.object(manual.mock_openchart.MockClinicalPeer, "capability", side_effect=fault) as request:
                with self.assertRaises(ValueError):
                    self.approve()
                request.assert_called_once_with()
        with patch.object(manual.mock_openchart.MockClinicalPeer, "capability", return_value={"payload": {
            "billable_facts_supported": False,
        }}), self.assertRaises(ValueError):
            self.approve()
        options["billable_facts_supported"] = True
        with patch.object(manual.mock_openchart.MockClinicalPeer, "read_facts", return_value={"payload": {"result": "no_billable_facts"}}):
            with self.assertRaises(ValueError):
                self.approve()

    @skipUnless(SCHEMA, "requires the clinical-facts contract")
    def test_unsupported_flu_visit_cannot_be_reclassified_as_office(self):
        self.link()
        self.case.update(place_of_service="11", manual_diagnoses="I10",
                         charges=[{"procedure_code": "99213", "charge": 17, "units": 1, "diagnosis_pointers": "1"}])
        with self.assertRaises(ValueError):
            self.prepare(self.approve())

    def test_linked_mode_never_defaults_to_a_portable_signed_fixture_when_config_is_lost(self):
        self.config["open_practice_manual_charge_entry"] = "linked"
        with self.assertRaises(ValueError):
            billing.read_mock_billing_facts(REF)
