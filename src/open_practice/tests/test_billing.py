import json
import os
from copy import deepcopy
from datetime import datetime
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase, skipUnless
from unittest.mock import patch

from claimlab.x837p import parse, validate
from open_practice.billing import build_test_batch, prepare_test_batch, validate_test_batch
from open_practice.charting import BillingFacts, read_billing_facts
from open_practice.frozen_837p import freeze_837p, load_frozen_json, render_frozen_837p
from open_practice.mock_openchart import (
    desk_encounter_reference, read_mock_billing_facts, read_mock_response, registry_flu_encounter_reference,
)
from open_practice.registry.patients import parse_identity
from open_practice.test_subscriber_roster import ApprovedSyntheticRoster, load_approved_synthetic_roster


NOW = datetime(2026, 11, 26, 10, 30)
# Historical rehearsal value used only to reproduce frozen evidence from before PR-14.
LEGACY_DEMO_FAMILY = "PATIENT1"
# Format-only fixture for the private CSV loader. Never a payer approval.
# Public CMS MBI format example, isolated tests only (fixture-provenance.md).
SYNTHETIC_ROSTER_MBI = "1EG4TE5MK73"
SYNTHETIC_ROSTER_CSV = (
    "subscriber_ref,patient_first_name,patient_last_name,date_of_birth,administrative_sex,"
    "address,city,state,postal_code,member_id\n"
    f"BILLING-TEST-000001,EXAMPLE,ROSTERTEST,1950-01-01,F,20 EXAMPLE AVE,DENVER,CO,80201,{SYNTHETIC_ROSTER_MBI}\n"
)
SETTINGS = {
    "submitter_id": "DEMOCO01",
    "submitter_name": "EXAMPLE BILLING",
    "contact_name": "BILLING TEST",
    "contact_phone": "3035550100",
    "provider_type": "Organization",
    "provider_name": "EXAMPLE COLORADO PRACTICE",
    # Synthetic 90000000x provider fixtures. See tests/registry/fixture-provenance.md.
    "billing_npi": "9000000015",
    "tax_qualifier": "EI",
    "tax_id": "123456789",
    "address": "10 EXAMPLE ST",
    "city": "DENVER",
    "state": "CO",
    "postal_code": "802010001",
    "rendering_first_name": "TEST",
    "rendering_last_name": "CLINICIAN",
    "rendering_npi": "9000000023",
}
FLU_SETTINGS = {**SETTINGS, "provider_name": "MEDS RX INC"}
SYNTHETIC_ALF = {
    "service_facility_name": "EXAMPLE ASSISTED LIVING",
    "service_facility_address": "100 DEMO ALF WAY",
    "service_facility_address_2": "BUILDING B",
    "service_facility_city": "DENVER",
    "service_facility_state": "CO",
    "service_facility_postal_code": "80224-0123",
    "service_facility_npi": "9000000031",
}


def sample_case(number=1):
    encounter_ref = f"OC-MOCK-{number:06d}"
    facts = read_mock_billing_facts(encounter_ref)
    return {
        "name": f"OPC-{number:09d}",
        "chart_encounter_ref": encounter_ref,
        "subscriber_ref": facts.subscriber_ref,
        "chart_revision": facts.revision,
        "coverage_verified": 1,
        "charges": [
            {"procedure_code": "99213", "charge": "149.90", "units": 1, "diagnosis_pointers": "1,2"},
            {"procedure_code": "G0008", "charge": "0.10", "units": 1, "diagnosis_pointers": "2"},
        ],
    }


def sample_flu_case(place_of_service):
    encounter_ref = "OC-MOCK-FLU-000001"
    facts = read_mock_billing_facts(encounter_ref)
    return {
        "name": "OPC-000000001",
        "chart_encounter_ref": encounter_ref,
        "subscriber_ref": facts.subscriber_ref,
        "chart_revision": facts.revision,
        "coverage_verified": 1,
        "place_of_service": place_of_service,
        "charges": [{"procedure_code": "G0008", "charge": "25.00", "units": 1, "diagnosis_pointers": "1"}],
    }


class FrozenSplitTest(TestCase):
    def setUp(self):
        options = {"control_number": 121, "now": NOW}
        batch = prepare_test_batch(FLU_SETTINGS, [sample_flu_case("01")], **options)
        self.billing, self.phi = freeze_837p(batch, **options)

    def test_rejects_nested_duplicate_keys_and_excessive_nesting(self):
        for raw in ('{"roster":{"key":"SYNTHETIC","key":"valid"}}', "[" * 2000 + "]" * 2000):
            with self.assertRaisesRegex(ValueError, "^Invalid frozen record[.]$"):
                load_frozen_json(raw)

    def test_frozen_json_depth_counts_containers_in_text_and_bytes(self):
        # A filing envelope may contain both objects and arrays.
        limit = '{"rows":[' * 32 + '"[]{}"' + ']}' * 32
        self.assertEqual(load_frozen_json(limit), json.loads(limit))
        for raw in ('[' + limit + ']', '{"batch":' + limit + '}'):
            for payload in (raw, raw.encode("utf-8")):
                with self.subTest(container=raw[0], kind=type(payload).__name__):
                    with self.assertRaisesRegex(ValueError, "^Invalid frozen record[.]$"):
                        load_frozen_json(payload)

    def test_rejects_protected_values_moved_into_billing_even_with_identical_bytes(self):
        # Replacing a gap with its value keeps the outbound digest unchanged.
        for tag, value in (("NM1", "SYNTH000001"), ("HI", "ABK:Z23"), ("CLM", "OPC-000000001"), ("SV1", "HC:G0008")):
            with self.subTest(segment=tag):
                billing, phi = deepcopy(self.billing), deepcopy(self.phi)
                key = next(k for k, row in phi.items() if value in row)
                fields = billing["segments"][int(key)]
                offset = phi[key].index(value)
                gaps = [pos for pos, item in enumerate(fields) if item is None]
                fields[gaps[offset]] = phi[key].pop(offset)
                if not phi[key]:
                    del phi[key]
                with self.assertRaises(ValueError) as error:
                    render_frozen_837p(billing, phi)
                self.assertNotIn(value, str(error.exception))

    def test_rejects_restricted_copy_in_unrecognized_metadata(self):
        with self.assertRaises(ValueError) as failure:
            render_frozen_837p({**self.billing, "patient": self.phi}, self.phi)
        self.assertNotIn("SYNTH000001", str(failure.exception))

    def test_rejects_hidden_boundaries_and_wrong_container_types(self):
        key = next(k for k, row in self.phi.items() if len(row) == 1)
        one = self.phi[key][0]
        for invalid in ({one: None}, None, [None], [one + "~"], ["*" + one]):
            with self.assertRaises(ValueError):
                render_frozen_837p(self.billing, {**self.phi, key: invalid})
        with self.assertRaises(ValueError):
            render_frozen_837p({**self.billing, "version": True}, self.phi)
        control = next(row for row in self.billing["segments"] if row[0] == "HL")
        control[-2:] = ["*".join(control[-2:])]
        with self.assertRaises(ValueError):
            render_frozen_837p(self.billing, self.phi)


class BillingTest(TestCase):
    def test_ready_demo_office_appointment_freezes_its_booked_service_date(self):
        appointment = {
            "patient": "demo-02", "location": "clinic", "mode": "in-person",
            "stage": "wrapped", "day": "2026-11-27", "slot": "10:15",
        }
        reference = desk_encounter_reference(appointment)
        self.assertEqual(reference, "OC-MOCK-DESK-000002-20261127T1015")
        facts = read_mock_billing_facts(reference)
        self.assertEqual(facts.subscriber_ref, "BILLING-TEST-000002")
        self.assertEqual(facts.service_date.isoformat(), "2026-11-27")
        self.assertEqual(facts.diagnoses, ("E11.9", "I10"))

        case = {
            **sample_case(2), "chart_encounter_ref": reference, "chart_revision": facts.revision,
            "charges": [{"procedure_code": "99213", "charge": "149.90", "units": 1, "diagnosis_pointers": "1,2"}],
        }
        now = NOW.replace(day=27)
        data = prepare_test_batch(SETTINGS, [case], control_number=121, now=now)
        billing, restricted = freeze_837p(data, control_number=121, now=now)
        reconstructed = render_frozen_837p(billing, restricted)
        validate_test_batch(reconstructed)
        self.assertEqual(reconstructed, build_test_batch(SETTINGS, [case], control_number=121, now=now))
        segments = parse(reconstructed.decode("ascii"))
        self.assertEqual(segments[0][15], "T")
        self.assertIn(["DTP", "472", "D8", "20261127"], segments)
        self.assertIn(["HI", "ABK:E119", "ABF:I10"], segments)

        for changed in ({"stage": "ended"}, {"patient": "patient-" + "a" * 32},
                        {"mode": "telemedicine"}, {"location": "home-" + "a" * 32}):
            with self.subTest(changed=changed), self.assertRaisesRegex(ValueError, "wrapped in-person"):
                desk_encounter_reference({**appointment, **changed})

    def test_registry_flu_mock_uses_the_booking_reference_date_and_linked_subscriber(self):
        appointment = "visit-" + "a" * 64
        subscriber = "BILLING-TEST-000001"
        encounter = registry_flu_encounter_reference(appointment, "2026-11-21", "09:10", subscriber)
        facts = read_mock_billing_facts(encounter)
        self.assertEqual((facts.subscriber_ref, str(facts.service_date), list(facts.diagnoses)),
                         (subscriber, "2026-11-21", ["Z23"]))
        self.assertEqual(registry_flu_encounter_reference(appointment, "2026-11-21", "09:10", subscriber), encounter)
        self.assertNotEqual(
            registry_flu_encounter_reference("visit-" + "b" * 64, "2026-11-21", "09:10", subscriber), encounter,
        )
        with self.assertRaises(ValueError):
            registry_flu_encounter_reference(appointment, "2026-11-21", "09:10", "UNLINKED")

    def test_colorado_test_file_matches_the_billing_cases(self):
        cases = [sample_case(number) for number in range(1, 26)]
        text = build_test_batch(SETTINGS, cases, control_number=121, now=NOW).decode("ascii")
        segments = parse(text)
        claim_segments = [segment for segment in segments if segment[0] == "CLM"]
        payer_segments = [segment for segment in segments if segment[:2] == ["NM1", "PR"]]
        self.assertEqual(len(claim_segments), 25)
        self.assertEqual({segment[1] for segment in claim_segments}, {case["name"] for case in cases})
        self.assertEqual({segment[2] for segment in claim_segments}, {"150"})
        self.assertEqual({segment[9] for segment in payer_segments}, {"04112"})
        self.assertEqual(segments[0][13:16], ["000000121", "1", "T"])
        self.assertEqual(segments[0][7:9], ["27", "04112          "])
        self.assertEqual(segments[1][3], "04112")
        self.assertEqual(segments[-1][2], "000000121")
        self.assertIn("SV1*HC:99213*149.9*UN*1***1:2~", text)
        self.assertIn("NM1*82*1*CLINICIAN*TEST****XX*9000000023~", text)
        self.assertEqual({segment[5] for segment in claim_segments}, {"11:B:1"})

    def test_rehearsal_members_remain_private_and_reconstruct_without_the_live_exporter(self):
        cases = [sample_case(number) for number in range(1, 26)]
        options = {"control_number": 121, "now": NOW}
        data = prepare_test_batch(SETTINGS, cases, **options)
        expected = build_test_batch(SETTINGS, cases, **options)
        billing, phi = freeze_837p(data, **options)
        redacted = json.dumps(billing)
        for index, claim in enumerate(data["claims"], 1):
            patient = claim["patient"]
            self.assertTrue(patient["member_id"] == f"SYNTH{index:06d}")
            self.assertTrue(patient["member_id"] not in redacted)
            self.assertTrue("EXAMPLE" in patient["address"] and patient["first"] == "EXAMPLE")
            patient["member_id"] = "SYNTH-CHANGED"
        with patch("claimlab.x837p.build_segments", side_effect=AssertionError("re-export")):
            actual = render_frozen_837p(json.loads(redacted), json.loads(json.dumps(phi)))
        self.assertTrue(actual == expected)
        self.assertEqual(sha256(actual).digest(), sha256(expected).digest())

    def test_flu_administration_uses_chart_diagnosis_and_selected_place_of_service(self):
        for pos in ("01", "60"):
            with self.subTest(place_of_service=pos):
                payload = build_test_batch(FLU_SETTINGS, [sample_flu_case(pos)], control_number=121, now=NOW)
                segments = parse(payload.decode("ascii"))
                self.assertEqual([segment[5] for segment in segments if segment[0] == "CLM"], [f"{pos}:B:1"])
                self.assertEqual([segment[1:] for segment in segments if segment[0] == "HI"], [["ABK:Z23"]])
                self.assertEqual([segment[1:] for segment in segments if segment[0] == "SV1"],
                                 [["HC:G0008", "25", "UN", "1", "", "", "1"]])
                self.assertIn(b"NM1*85*2*MEDS RX INC*", payload)
                self.assertIn(b"*PI*04112~", payload)
                self.assertEqual(segments[0][15], "T")
                self.assertNotIn(b"NM1*77*", payload)

    def test_flu_administration_from_a_signed_visit_uses_the_selected_test_pos(self):
        case = dict(sample_flu_case("60"), chart_encounter_ref="SYN-VISIT-01")
        facts = BillingFacts(case["subscriber_ref"], NOW.date(), ("Z23",), case["chart_revision"])
        with patch("open_practice.billing.billing_facts", return_value=facts) as read:
            for pos in ("01", "60"):
                with self.subTest(pos=pos):
                    data = build_test_batch(
                        FLU_SETTINGS, [dict(case, place_of_service=pos)], control_number=121, now=NOW,
                    )
                    self.assertIn(f"*{pos}:B:1*".encode(), data)
                    self.assertIn(b"HI*ABK:Z23~", data)
                    self.assertIn(b"SV1*HC:G0008*25*UN*1***1~", data)
                    read.assert_called_with("SYN-VISIT-01")

    def test_flu_administration_without_a_mock_reference_still_requires_full_review(self):
        case = dict(sample_flu_case("60"), chart_encounter_ref="SYN-VISIT-01")
        facts = BillingFacts(case["subscriber_ref"], NOW.date(), ("Z23",), case["chart_revision"])
        line, = case["charges"]
        with patch("open_practice.billing.billing_facts", return_value=facts):
            for changes, message in (
                ({"place_of_service": ""}, "place of service 01 or 60"),
                ({"place_of_service": "11"}, "place of service 01 or 60"),
                ({"charges": [dict(line, units=2)]}, "single G0008 line"),
                ({"charges": [line, line]}, "single G0008 line"),
                ({"chart_revision": "stale"}, "handoff changed"),
                ({"coverage_verified": 0}, "Verify primary Medicare"),
            ):
                with self.subTest(changes=changes), self.assertRaisesRegex(ValueError, message):
                    build_test_batch(FLU_SETTINGS, [{**case, **changes}], control_number=121, now=NOW)
        other = BillingFacts(facts.subscriber_ref, facts.service_date, ("I10",), facts.revision)
        with patch("open_practice.billing.billing_facts", return_value=other):
            with self.assertRaisesRegex(ValueError, "linked to Z23"):
                build_test_batch(FLU_SETTINGS, [case], control_number=121, now=NOW)

    def test_new_colorado_batch_rejects_invalid_provider_npi_check_digits(self):
        for field, npi, role in (
            ("billing_npi", "1234567894", "billing"),
            ("rendering_npi", "1111111111", "rendering"),
        ):
            with self.subTest(field=field), self.assertRaisesRegex(ValueError, f"{role} NPI has an invalid check digit"):
                build_test_batch({**FLU_SETTINGS, field: npi}, [sample_flu_case("60")], control_number=121, now=NOW)

    def test_new_colorado_batch_requires_a_physical_billing_provider_address(self):
        options = {"control_number": 121, "now": NOW}
        case = sample_flu_case("60")
        for address in (" p.o. box 200 ", "PO BOX 200", "P O BOX 200", "POST OFFICE BOX 200",
                        "POST-OFFICE BOX 200", "LOCK BOX 200", "LOCKBOX 200", "LOCK BIN 200"):
            with self.subTest(address=address), self.assertRaisesRegex(
                ValueError, "billing provider's physical street address",
            ):
                build_test_batch({**FLU_SETTINGS, "address": address}, [case], **options)

        street = {**FLU_SETTINGS, "address": "100 BOX CANYON SYNTHETIC RD"}
        payload = build_test_batch(street, [case], **options)
        self.assertIn(b"N3*100 BOX CANYON SYNTHETIC RD~", payload)

    def test_rehearsal_names_mark_both_fields_and_preserve_historical_bytes(self):
        options = {"control_number": 121, "now": NOW}
        cases = [sample_case(i) for i in range(1, 26)]
        payload = build_test_batch(SETTINGS, cases, **options)
        people = [s for s in parse(payload.decode("ascii")) if s[:2] == ["NM1", "IL"]]
        self.assertEqual([(s[9], s[3], s[4]) for s in people], [
            (f"SYNTH{i:06d}", f"DEMO-PATIENT{i}", "EXAMPLE") for i in range(1, 26)
        ])

        historical = prepare_test_batch(SETTINGS, cases, **options)
        for claim in historical["claims"]:
            claim["patient"]["last"] = claim["patient"]["last"].removeprefix("DEMO-")
        redacted, restricted = freeze_837p(historical, **options)
        with patch("open_practice.billing.get_test_subscriber", side_effect=AssertionError("live lookup")):
            restored = render_frozen_837p(redacted, restricted)
        self.assertEqual(sha256(restored).hexdigest(),
                         "616b11d0ca253e4f535975b3461c4b3d7068f99b17aa914a8f420ad3f5c61f72")

    def test_legacy_frozen_claim_keeps_its_original_bytes_after_address_validation(self):
        options = {"control_number": 121, "now": NOW}
        data = prepare_test_batch(FLU_SETTINGS, [sample_flu_case("60")], **options)
        data["claims"][0]["patient"]["last"] = LEGACY_DEMO_FAMILY
        data["billing_provider"]["address"] = "P.O. BOX 200"
        billing, restricted = freeze_837p(data, **options)

        reconstructed = render_frozen_837p(billing, restricted)
        self.assertIn(b"N3*P.O. BOX 200~", reconstructed)
        self.assertEqual(sha256(reconstructed).hexdigest(),
                         "bc74de5a714db694d9bd33b83604aaef62fd707d7c38f345aa1b769161a225f9")

    def test_legacy_frozen_claim_keeps_its_original_bytes_after_npi_validation(self):
        options = {"control_number": 121, "now": NOW}
        data = prepare_test_batch(FLU_SETTINGS, [sample_flu_case("60")], **options)
        data["claims"][0]["patient"]["last"] = LEGACY_DEMO_FAMILY
        data["claims"][0]["claim"]["rendering_provider"]["npi"] = "1111111111"
        billing, restricted = freeze_837p(data, **options)
        reconstructed = render_frozen_837p(billing, restricted)
        self.assertIn(b"NM1*82*1*CLINICIAN*TEST****XX*1111111111~", reconstructed)
        self.assertEqual(sha256(reconstructed).hexdigest(),
                         "c728a2cc98008024ac5673f34ba129a7f408ed3bd0708dc1e4798a2d861ee481")

    def test_linked_subscriber_must_agree_with_the_approved_roster(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "roster.csv"
            path.write_text(SYNTHETIC_ROSTER_CSV, encoding="utf-8")
            roster = load_approved_synthetic_roster(path, "LOCAL-IDENTITY-ACCEPTANCE")
        patient = parse_identity({"given": ["Example"], "family": "Rostertest"}, "1950-01-01")
        identity = {"binding_sha256": "a" * 64, "legal_name_key": patient["match_key"],
                    "birth_date": patient["birth_date"], "administrative_sex": "female"}
        case = {**sample_flu_case("60"), "synthetic_roster_sha256": roster.sha256,
                "registry_binding_sha256": identity["binding_sha256"]}
        options = {"control_number": 121, "now": NOW, "roster": roster}
        reference = case["subscriber_ref"]
        payload = build_test_batch(FLU_SETTINGS, [case], registry_identities={reference: identity}, **options)
        self.assertIn(b"DMG*D8*19500101*F~", payload)
        self.assertIn(b"NM1*IL*1*ROSTERTEST*EXAMPLE*", payload)
        self.assertNotIn(b"DEMO-PATIENT", payload)
        for updated, problem in (
            ({"administrative_sex": "other"}, "administrative sex"),
            ({"administrative_sex": "unknown"}, "administrative sex"),
            ({"birth_date": "1950-01-02"}, "legal name and birth date"),
            ({"binding_sha256": "b" * 64}, "registry binding"),
        ):
            with self.subTest(updated=updated), self.assertRaisesRegex(ValueError, problem):
                build_test_batch(FLU_SETTINGS, [case], registry_identities={reference: {**identity, **updated}}, **options)

    def test_release_checks_the_exact_coverage_for_the_chart_service_day(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "roster.csv"
            path.write_text(SYNTHETIC_ROSTER_CSV, encoding="utf-8")
            roster = load_approved_synthetic_roster(path, "LOCAL-IDENTITY-ACCEPTANCE")
        patient = parse_identity({"given": ["Example"], "family": "Rostertest"}, "1950-01-01")
        identity = {"binding_sha256": "a" * 64, "legal_name_key": patient["match_key"],
                    "birth_date": patient["birth_date"], "administrative_sex": "female"}
        case = {**sample_flu_case("60"), "synthetic_roster_sha256": roster.sha256,
                "registry_binding_sha256": identity["binding_sha256"]}
        day = read_mock_billing_facts(case["chart_encounter_ref"]).service_date.isoformat()
        case["service_date"] = day
        reference = case["subscriber_ref"]

        def render(row, binding):
            return build_test_batch(FLU_SETTINGS, [row], registry_identities={reference: binding},
                                    control_number=121, now=NOW, roster=roster)

        baseline = render(case, identity)
        wrong_date = {**case, "service_date": "2025-01-01"}
        with self.assertRaisesRegex(ValueError, "chart service date"):
            render(wrong_date, identity)
        version = "d" * 32
        approved = {**case, "registry_coverage_sha256": sha256(version.encode()).hexdigest()}
        linked = {**identity, "coverage_versions": {day: version}}
        self.assertEqual(render(approved, linked), baseline)
        with self.assertRaisesRegex(ValueError, "chart service date"):
            render({**approved, "service_date": "2025-01-01"},
                   {**identity, "coverage_versions": {"2025-01-01": version}})
        for invalid, binding in (
            (case, linked), (approved, identity), (approved, {**identity, "coverage_versions": {day: "e" * 32}}),
            (approved, {**identity, "coverage_versions": {"2025-01-01": version}}),
            ({**approved, "service_date": "2025-01-01"}, linked),
        ):
            with self.subTest(binding=binding), self.assertRaisesRegex(ValueError, "coverage version"):
                render(invalid, binding)

    def test_flu_administration_exports_2310c_with_optional_facility_npi(self):
        for npi in (SYNTHETIC_ALF["service_facility_npi"], ""):
            with self.subTest(facility_npi_supplied=bool(npi)):
                case = {**sample_flu_case("60"), **SYNTHETIC_ALF, "service_facility_npi": npi}
                payload = build_test_batch(FLU_SETTINGS, [case], control_number=121, now=NOW)
                segments = parse(payload.decode("ascii"))
                rendering_index = next(i for i, row in enumerate(segments) if row[:2] == ["NM1", "82"])
                facility_name = ["NM1", "77", "2", "EXAMPLE ASSISTED LIVING"]
                if npi:
                    facility_name += ["", "", "", "", "XX", npi]
                self.assertEqual(segments[rendering_index + 1:rendering_index + 5], [
                    facility_name,
                    ["N3", "100 DEMO ALF WAY", "BUILDING B"],
                    ["N4", "DENVER", "CO", "802240123"],
                    ["LX", "1"],
                ])
                self.assertIn(b"N3*10 EXAMPLE ST~N4*DENVER*CO*802010001~REF*EI*", payload)
                self.assertIn(b"N3*20 EXAMPLE AVE~N4*DENVER*CO*80201~DMG*", payload)

    def test_service_facility_rejects_incomplete_or_invalid_values(self):
        for change, error in [
            ({"service_facility_name": ""}, "service facility name"),
            ({"service_facility_address": "P.O. BOX 200"}, "physical street address"),
            ({"service_facility_postal_code": "80224"}, "service facility postal code"),
            ({"service_facility_npi": "123456789"}, "service facility npi"),
            ({"service_facility_npi": "1999999993"}, "service facility NPI has an invalid check digit"),
        ]:
            with self.subTest(error=error), self.assertRaisesRegex(ValueError, error):
                case = {**sample_flu_case("60"), **SYNTHETIC_ALF, **change}
                build_test_batch(FLU_SETTINGS, [case], control_number=121, now=NOW)

    def test_flu_administration_rejects_missing_pos_and_other_service_lines(self):
        for pos in ("", "11"):
            with self.subTest(place_of_service=pos), self.assertRaisesRegex(ValueError, "place of service 01 or 60"):
                build_test_batch(FLU_SETTINGS, [sample_flu_case(pos)], control_number=121, now=NOW)

        for change in ({"procedure_code": "90662"}, {"procedure_code": "99213"}, {"units": 2}):
            with self.subTest(line_change=change):
                case = sample_flu_case("60")
                case["charges"][0].update(change)
                with self.assertRaisesRegex(ValueError, "single G0008 line"):
                    build_test_batch(FLU_SETTINGS, [case], control_number=121, now=NOW)

    def test_novitas_edits_reject_malformed_test_files(self):
        text = build_test_batch(SETTINGS, [sample_case()], control_number=121, now=NOW).decode("ascii")
        for original, changed, expected in [
            ("*27*04112", "*99*04112", "ISA05 and ISA07"),
            ("*1*T*:~", "*1*P*:~", "ISA15=T"),
            ("005010X222A1", "005010X222", "implementation version"),
            ("*2*1*22*0~", "*2*9*22*0~", "billing provider or its self subscriber"),
            ("*2*1*22*0~", "*2*1*23*0~", "billing provider or its self subscriber"),
            ("*P*18*", "*P*19*", "a self subscriber"),
            ("OPC-000000001*", "EXAMPLE-CLAIM-00001*", "CLM01"),
            ("*UN*1***1:2", "*UN*01***1:2", "without leading zeros"),
            ("*PI*04112~", "*PI*04112 ~", "trailing space"),
        ]:
            with self.subTest(expected=expected):
                self.assertTrue(any(expected in error for error in validate(text.replace(original, changed), novitas=True)))

    def test_billing_scrub_holds_invalid_inputs(self):
        cases = [
            ("coverage_verified", 0, "Verify primary"),
            ("charges", [], "At least one service"),
            ("chart_revision", "STALE", "handoff changed"),
            ("chart_encounter_ref", "UNKNOWN", "mock openChart encounter"),
        ]
        for field, value, error in cases:
            with self.subTest(field=field):
                case = sample_case()
                case[field] = value
                with self.assertRaisesRegex(ValueError, error):
                    build_test_batch(SETTINGS, [case], control_number=1, now=NOW)

        for field, value, error in [
            ("charge", "149.901", "amounts in cents"),
            ("diagnosis_pointers", "3", "distinct diagnoses"),
            ("units", 0, "positive whole number"),
        ]:
            with self.subTest(field=field):
                case = deepcopy(sample_case())
                case["charges"][0][field] = value
                with self.assertRaisesRegex(ValueError, error):
                    build_test_batch(SETTINGS, [case], control_number=1, now=NOW)

    def test_batch_requires_colorado_and_distinct_cases(self):
        case = sample_case()
        with self.assertRaisesRegex(ValueError, "appear once"):
            build_test_batch(SETTINGS, [case, case], control_number=1, now=NOW)
        with self.assertRaisesRegex(ValueError, "Colorado billing"):
            build_test_batch({**SETTINGS, "state": "PR"}, [case], control_number=1, now=NOW)

    def test_export_uses_chart_diagnosis_and_subscriber_roster(self):
        case = {**sample_case(), "diagnoses": "Z00.0", "member_id": "OVERRIDE001"}
        text = build_test_batch(SETTINGS, [case], control_number=1, now=NOW).decode("ascii")
        self.assertIn("HI*ABK:E119*ABF:I10~", text)
        self.assertIn("*MI*SYNTH000001~", text)
        self.assertNotIn("OVERRIDE001", text)
        self.assertNotIn("Z000", text)

    def test_approved_subscriber_cannot_change_before_freeze(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "subscriber-roster.csv"
            path.write_bytes(SYNTHETIC_ROSTER_CSV.encode("ascii"))
            roster = load_approved_synthetic_roster(path, "LOCAL-IMMUTABILITY")

        case = {**sample_flu_case("60"), "synthetic_roster_sha256": roster.sha256}
        ref = case["subscriber_ref"]
        options = {"control_number": 121, "now": NOW}
        approved = build_test_batch(FLU_SETTINGS, [case], roster=roster, **options)
        with self.assertRaises(TypeError):
            roster.get_subscriber(ref)["address"] = "30 SYNTHETIC AVE"
        with self.assertRaises(TypeError):
            roster.subscribers[ref]["patient_last_name"] = "SYNTHETIC REPLACEMENT"
        with self.assertRaises(TypeError):
            roster.subscribers[ref] = {}

        data = prepare_test_batch(FLU_SETTINGS, [case], roster=roster, **options)
        redacted, restricted = freeze_837p(data, **options)
        self.assertTrue(render_frozen_837p(redacted, restricted) == approved)
        self.assertEqual(roster.sha256, sha256(SYNTHETIC_ROSTER_CSV.encode("ascii")).hexdigest())

    def test_approved_roster_owns_its_rows_and_omits_them_from_diagnostics(self):
        ref = "BILLING-TEST-000001"
        row = {"member_id": SYNTHETIC_ROSTER_MBI}
        source = {ref: row}
        roster = ApprovedSyntheticRoster("LOCAL-IMMUTABILITY", "a" * 64, source)
        self.assertTrue(SYNTHETIC_ROSTER_MBI not in repr(roster) and ref not in repr(roster))
        row.clear()
        source.clear()
        self.assertTrue(roster.get_subscriber(ref)["member_id"] == SYNTHETIC_ROSTER_MBI)

    def test_approved_roster_requires_valid_rows_and_never_falls_back(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "subscriber-roster.csv"
            with self.assertRaisesRegex(ValueError, "readable UTF-8 CSV"):
                load_approved_synthetic_roster(path, "LOCAL-E2E")
            for csv_text, error in [
                ("name,identifier\n", "headers"),
                (SYNTHETIC_ROSTER_CSV.replace(SYNTHETIC_ROSTER_MBI, "SYNTH000001"), "invalid MBI"),
                (SYNTHETIC_ROSTER_CSV + SYNTHETIC_ROSTER_CSV.splitlines()[1], "duplicate reference"),
            ]:
                with self.subTest(error=error):
                    path.write_text(csv_text, encoding="utf-8")
                    with self.assertRaisesRegex(ValueError, error):
                        load_approved_synthetic_roster(path, "LOCAL-E2E")
            path.write_text(SYNTHETIC_ROSTER_CSV, encoding="utf-8")
            roster = load_approved_synthetic_roster(path, "LOCAL-E2E")

        for case, supplied_roster, error in [
            (sample_case(), roster, "approved against the current synthetic test roster"),
            ({**sample_case(), "synthetic_roster_sha256": roster.sha256}, None, "approved against the current synthetic test roster"),
            ({**sample_case(2), "synthetic_roster_sha256": roster.sha256}, roster, "no matching billing subscriber"),
        ]:
            with self.subTest(error=error):
                with self.assertRaisesRegex(ValueError, error):
                    build_test_batch(SETTINGS, [case], control_number=1, now=NOW, roster=supplied_roster)

    def test_export_holds_when_chart_facts_are_withdrawn(self):
        case = sample_case()
        response = read_mock_response(case["chart_encounter_ref"])
        response["payload"] = {"result": "no_billable_facts"}
        with patch("open_practice.mock_openchart.read_mock_response", return_value=response):
            with self.assertRaisesRegex(ValueError, "finalized, signed billing facts"):
                build_test_batch(SETTINGS, [case], control_number=1, now=NOW)

    def test_export_refuses_unversioned_chart_references_and_boolean_rank(self):
        case = sample_flu_case("60")
        ref = case["chart_encounter_ref"]
        invalid_fields = (
            ("encounter", "version", None, "versioned encounter reference"),
            ("encounter", "version", True, "versioned encounter reference"),
            ("encounter", "version", 0, "versioned encounter reference"),
            ("encounter", "version", "1", "versioned encounter reference"),
            ("condition", "id", None, "versioned condition reference"),
            ("condition", "id", " ", "versioned condition reference"),
            ("condition", "id", "x" * 129, "versioned condition reference"),
            ("condition", "version", None, "versioned condition reference"),
            ("condition", "version", True, "versioned condition reference"),
            ("condition", "version", -1, "versioned condition reference"),
            ("condition", "rank", True, "ranked ICD-10-CM encounter diagnoses"),
        )
        for resource, field, value, error in invalid_fields:
            with self.subTest(resource=resource, field=field, value=value):
                response = read_mock_response(ref)
                payload = response["payload"]
                record = payload["encounter"] if resource == "encounter" else payload["conditions"][0]
                if value is None:
                    del record[field]
                else:
                    record[field] = value
                with patch("open_practice.mock_openchart.read_mock_response", return_value=response):
                    with self.assertRaisesRegex(ValueError, error):
                        build_test_batch(FLU_SETTINGS, [case], control_number=1, now=NOW)

    def test_handoff_rejects_extra_clinical_content(self):
        ref = "OC-MOCK-000001"
        response = read_mock_response(ref)
        response["payload"]["intake"] = {}
        with self.assertRaisesRegex(ValueError, "only the diagnosis billing subset"):
            read_billing_facts(ref, response)

    def test_handoff_rejects_invalid_clinician_signatures(self):
        ref = "OC-MOCK-FLU-000001"
        invalid_fields = (
            {"signer_ref": True},
            {"signer_ref": " "},
            {"signer_ref": "x" * 129},
            {"signed_at": True},
            {"signed_at": "not-a-date-time"},
            {"signed_at": "2026-02-30T15:00:00Z"},
            {"signed_at": "2026-11-20T15:00:00"},
            {"signed_at": "2026-11-20T15:00:00-07:60"},
        )
        for fields in invalid_fields:
            with self.subTest(fields=fields):
                response = read_mock_response(ref)
                response["payload"]["documentation_final"].update(fields)
                with self.assertRaisesRegex(ValueError, "finalized, signed billing facts"):
                    read_billing_facts(ref, response)

    def test_handoff_accepts_valid_zoned_clinician_signatures(self):
        ref = "OC-MOCK-FLU-000001"
        for timestamp in ("2026-11-20T18:00:00Z", "2026-11-20t11:00:00.00001-07:00"):
            with self.subTest(timestamp=timestamp):
                response = read_mock_response(ref)
                response["payload"]["documentation_final"]["signed_at"] = timestamp
                self.assertEqual(read_billing_facts(ref, response).diagnoses, ("Z23",))

    @skipUnless(os.environ.get("CLINICAL_FACTS_SCHEMA"), "requires the pinned clinical-facts schema")
    def test_mock_handoffs_conform_to_the_pinned_clinical_facts_schema(self):
        self._assert_mock_handoffs_match_schema(
            os.environ["CLINICAL_FACTS_SCHEMA"], "6b2071fe61693d144aa91f4fc68e51d0cd7563d66b5cd2086f281a959f7e69ec",
        )

    @skipUnless(os.environ.get("RATIFIED_CLINICAL_FACTS_SCHEMA"), "requires the owner-ratified clinical-facts schema")
    def test_mock_handoffs_conform_to_the_ratified_clinical_facts_schema(self):
        validator = self._assert_mock_handoffs_match_schema(
            os.environ["RATIFIED_CLINICAL_FACTS_SCHEMA"],
            "9ae9648bd803f3bae6ee04fc0123409b741b8466a9a013f19d4dd91def07900d",
        )
        encounter = "OC-MOCK-FLU-000001"
        response = {**read_mock_response(encounter), "contract_version": "1.1"}
        self.assertFalse(validator.is_valid(response))
        with self.assertRaisesRegex(ValueError, "admitted billing facts response"):
            read_billing_facts(encounter, response)

    def _assert_mock_handoffs_match_schema(self, path, digest):
        from jsonschema import Draft202012Validator

        source = Path(path).read_bytes()
        self.assertEqual(sha256(source).hexdigest(), digest)
        schema = json.loads(source)
        Draft202012Validator.check_schema(schema)
        checker = Draft202012Validator.FORMAT_CHECKER
        self.assertIn("date-time", checker.checkers)
        validator = Draft202012Validator(schema, format_checker=checker)
        registry_ref = registry_flu_encounter_reference(
            "visit-" + "a" * 64, "2026-11-21", "10:45", "BILLING-TEST-000001",
        )
        encounters = (
            "OC-MOCK-000001", "OC-MOCK-FLU-000025", "OC-MOCK-DESK-000001-20261121T1045", registry_ref,
        )
        for encounter in encounters:
            with self.subTest(encounter=encounter):
                validator.validate(read_mock_response(encounter))
        return validator


class SubmittedDiagnosisTest(TestCase):
    def setUp(self):
        self.case = sample_flu_case("60")
        self.ref = self.case["chart_encounter_ref"]
        self.message = read_mock_response(self.ref)
        self.payload = build_test_batch(FLU_SETTINGS, [self.case, sample_case(2)], control_number=1, now=NOW)

    def test_extracts_only_one_claim_and_preserves_rank_and_decimal_points(self):
        from open_practice.frozen_837p import submitted_diagnoses

        self.assertEqual(submitted_diagnoses(self.payload, self.case["name"]), ["Z23"])
        self.assertEqual(submitted_diagnoses(self.payload, sample_case(2)["name"]), ["E11.9", "I10"])

    def test_rejects_missing_ambiguous_or_malformed_diagnoses(self):
        from open_practice.frozen_837p import submitted_diagnoses

        for wrong in (b"", b"HI*ABK:Z23~HI*ABK:I10~", b"HI*ABF:Z23~", b"HI*ABK:Z23*ABF:BAD!~"):
            with self.subTest(wrong=wrong), self.assertRaises(ValueError):
                submitted_diagnoses(self.payload.replace(b"HI*ABK:Z23~", wrong), self.case["name"])
        for bad in (self.payload.replace(b"OPC-000000002", b"OPC-000000001"), b""):
            with self.assertRaises(ValueError):
                submitted_diagnoses(bad, self.case["name"])

    def compare(self, response):
        from open_practice.mock_openchart import compare_mock_diagnoses

        with patch("open_practice.mock_openchart.read_mock_response", return_value=response):
            return compare_mock_diagnoses(self.ref, self.case["subscriber_ref"], self.case["chart_revision"], ["Z23"])

    def test_reads_fresh_signed_revision_and_keeps_original_separate(self):
        self.assertEqual(self.compare(self.message), {"status": "unchanged", "current": ["Z23"]})
        dx = self.message["payload"]["conditions"][0]
        dx["version"] = 2
        dx["code"]["code"] = "I10"
        self.assertEqual(self.compare(self.message), {"status": "changed", "current": ["I10"]})
        self.assertEqual(self.compare(read_mock_response(self.ref))["current"], ["Z23"])

    def test_omitted_decimal_does_not_look_like_a_clinical_correction(self):
        from open_practice.mock_openchart import compare_mock_diagnoses

        office = sample_case(2)
        ref = office["chart_encounter_ref"]
        chart = read_mock_response(ref)
        condition = chart["payload"]["conditions"][0]
        condition["version"] = 2
        condition["code"]["code"] = "E119"
        with patch("open_practice.mock_openchart.read_mock_response", return_value=chart):
            self.assertEqual(compare_mock_diagnoses(
                ref, office["subscriber_ref"], office["chart_revision"], ["E11.9", "I10"]
            ), {"status": "unchanged", "current": ["E11.9", "I10"]})

    def test_never_copies_an_untrusted_or_unavailable_chart_into_either_column(self):
        for keys, value in (
            (("issuer",), "another"),
            (("link_id",), "wrong-link"),
            (("subject", "openpractice_patient", "issuer"), "other"),
            (("subject", "openpractice_patient", "value"), "BILLING-TEST-000002"),
            (("subject", "ehr_patient", "value"), "other"),
            (("payload", "encounter", "id"), "OC-MOCK-FLU-000002"),
            (("payload", "encounter", "period", "start"), "2026-11-21T11:00:00-07:00"),
            (("payload", "documentation_final", "final"), False),
            (("payload", "conditions", 0, "code", "code"), "I10"),
            (("payload", "conditions", 0, "id"), "foreign-condition"),
            (("payload", "conditions", 0, "code", "code"), "<script>"),
            (("payload", "conditions"), [None]),
        ):
            response = deepcopy(self.message)
            node = response
            for key in keys[:-1]:
                node = node[key]
            node[keys[-1]] = value
            with self.subTest(keys=keys, value=value):
                self.assertEqual(self.compare(response), {"status": "unavailable", "current": []})
        self.message["payload"] = {"result": "no_billable_facts"}
        self.assertEqual(self.compare(self.message), {"status": "no_billable_facts", "current": []})
        self.message["link_id"] = "wrong-link"
        self.assertEqual(self.compare(self.message), {"status": "unavailable", "current": []})
        self.assertEqual(self.compare(None), {"status": "unavailable", "current": []})

    def test_cannot_rebind_the_submitted_diagnosis_to_another_case(self):
        from open_practice.mock_openchart import compare_mock_diagnoses

        case = self.case
        for ref, subscriber, revision, original in (
            ("OC-MOCK-FLU-000002", case["subscriber_ref"], case["chart_revision"], ["Z23"]),
            (self.ref, "BILLING-TEST-000002", case["chart_revision"], ["Z23"]),
            (self.ref, case["subscriber_ref"], "stale", ["Z23"]),
            (self.ref, case["subscriber_ref"], case["chart_revision"], ["I10"]),
        ):
            with self.subTest(ref=ref, subscriber=subscriber), patch(
                "open_practice.mock_openchart.read_mock_response", side_effect=AssertionError("Not linked")
            ):
                self.assertEqual(compare_mock_diagnoses(ref, subscriber, revision, original),
                                 {"status": "unavailable", "current": []})


class DocumentationHoldTest(TestCase):
    def setUp(self):
        from datetime import timezone

        self.visit = "visit-" + "1" * 64
        self.ref = registry_flu_encounter_reference(self.visit, "2026-11-26", "09:10", "BILLING-TEST-000001")
        self.now = NOW.replace(tzinfo=timezone.utc)
        self.deadline = "2026-11-26T03:32:00-07:00"

    def hold(self, deadline=None, now=None):
        from open_practice.documentation import documentation_hold

        return documentation_hold(self.ref, deadline, now=now or self.now)

    def test_unsigned_visit_waits_through_the_deadline_then_clears_only_on_signature(self):
        from datetime import timedelta

        unsigned = read_mock_response(self.ref)
        unsigned["payload"]["documentation_final"] = {"final": False}
        with patch("open_practice.mock_openchart.read_mock_response", return_value=unsigned):
            self.assertEqual(self.hold(self.deadline), {
                "status": "unsigned", "deadline_at": "2026-11-26T10:32:00Z", "remaining_seconds": 120,
            })
            for elapsed, remaining in [(1, 119), (119, 1), (120, 0), (900, 0)]:
                hold = self.hold(self.deadline, self.now + timedelta(seconds=elapsed))
                self.assertEqual((hold["status"], hold["remaining_seconds"]), ("unsigned", remaining))
        self.assertIsNone(self.hold(self.deadline))

    def test_never_infers_a_filing_period_or_treats_a_naive_timestamp_as_utc(self):
        with patch("open_practice.mock_openchart.read_mock_response", side_effect=TimeoutError("private")):
            for bad in (None, "", 42, "2026-12-01", "2026-12-01T10:00:00", "2026-02-30T10:00:00Z"):
                with self.subTest(bad=bad):
                    self.assertEqual(self.hold(bad), {
                        "status": "unavailable", "deadline_at": None, "remaining_seconds": None,
                    })

    def test_missing_signer_or_bad_signature_never_allows_billing(self):
        for signature in (None, {"final": True}, {"final": True, "signer_ref": "  ", "signed_at": self.deadline},
                          {"final": True, "signer_ref": "PRIVATE", "signed_at": "not-a-time"}):
            msg = read_mock_response(self.ref)
            msg["payload"]["documentation_final"] = signature
            with patch("open_practice.mock_openchart.read_mock_response", return_value=msg):
                self.assertEqual(self.hold(self.deadline)["status"], "unsigned")
                with self.assertRaises(ValueError):
                    read_mock_billing_facts(self.ref)

    def test_only_the_expected_signed_encounter_can_be_used(self):
        for field, value in (("issuer", "other"), ("link_id", "unrelated"), ("subject", {}), ("payload", None),
                             ("payload", {"result": "no_billable_facts"})):
            msg = read_mock_response(self.ref)
            msg[field] = value
            with self.subTest(field=field), patch("open_practice.mock_openchart.read_mock_response", return_value=msg):
                self.assertEqual(self.hold(self.deadline)["status"], "unavailable")
                with self.assertRaises(ValueError):
                    read_mock_billing_facts(self.ref)

    def test_site_unsigned_fixture_blocks_a_previously_approved_case_and_only_that_encounter(self):
        import sys
        from types import SimpleNamespace

        case = sample_flu_case("60")
        ref = case["chart_encounter_ref"]
        conf = {"open_practice_novitas_test": 1, "open_practice_mock_unsigned_encounters": [ref]}
        with patch.dict(sys.modules, frappe=SimpleNamespace(conf=conf)):
            self.assertFalse(read_mock_response(ref)["payload"]["documentation_final"]["final"])
            self.assertIsNone(self.hold(self.deadline))
            with self.assertRaisesRegex(ValueError, "finalized, signed"):
                build_test_batch(FLU_SETTINGS, [case], control_number=1, now=NOW)
            conf["open_practice_mock_unsigned_encounters"] = []
            self.assertIn(b"HI*ABK:Z23~", build_test_batch(FLU_SETTINGS, [case], control_number=1, now=NOW))

    def test_patient_report_or_unknown_signer_cannot_make_a_mock_visit_billable(self):
        from open_practice.mock_openchart import compare_mock_diagnoses

        ref = "OC-MOCK-FLU-000001"
        approved = read_mock_billing_facts(ref)
        for path, field, value in (
            (("documentation_final",), "signer_ref", "OC-PATIENT-000001"),
            (("documentation_final",), "signer_ref", "UNKNOWN"),
            (("conditions", 0), "patient_reported", True),
            (("conditions", 0), "verification_status", "unconfirmed"),
            (("conditions", 0), "category", "problem-list-item"),
            (("encounter",), "note", "PRIVATE"),
            (("encounter", "period"), "text", "PRIVATE"),
            (("conditions", 0, "code"), "display", "PRIVATE"),
            (("documentation_final",), "note", "PRIVATE"),
        ):
            with self.subTest(path=path, field=field):
                response = read_mock_response(ref)
                target = response["payload"]
                for key in path:
                    target = target[key]
                target[field] = value
                with patch("open_practice.mock_openchart.read_mock_response", return_value=response):
                    with self.assertRaises(ValueError) as rejected:
                        read_mock_billing_facts(ref)
                    self.assertNotIn("PRIVATE", str(rejected.exception))
                    comparison = compare_mock_diagnoses(ref, approved.subscriber_ref, approved.revision, ["Z23"])
                    self.assertEqual(comparison, {"status": "unavailable", "current": []})
