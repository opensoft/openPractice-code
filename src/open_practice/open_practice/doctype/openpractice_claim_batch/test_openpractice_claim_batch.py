from base64 import b64encode
import json
from hashlib import sha256
from pathlib import Path
from unittest.mock import patch

import frappe
from frappe.tests.utils import FrappeTestCase
from frappe.utils import now_datetime

from claimlab import x837p
from open_practice.billing import build_test_batch
from open_practice.mock_openchart import read_mock_response
from open_practice.open_practice.doctype.openpractice_claim_batch.openpractice_claim_batch import (
    _read_frozen_pair, compare_submitted_diagnoses, download_837p, record_novitas_acknowledgment,
)
from open_practice.patches.archive_manual_novitas_acknowledgments import execute as archive_manual_acks
from open_practice.patches.close_277ca_after_rejected_999 import execute as close_historical_rejections
from open_practice.site import load_site_roster
from open_practice.tests.test_billing import (
    FLU_SETTINGS, SYNTHETIC_ALF, SYNTHETIC_ROSTER_CSV, SYNTHETIC_ROSTER_MBI, sample_flu_case,
)

from open_practice.tests.test_novitas_ack import (
    mismatched_report_isa_party, response_277, response_999, response_ta1,
)


class TestOpenPracticeClaimBatch(FrappeTestCase):
    def test_releases_frozen_submission_and_reconstructs_after_live_data_and_exporter_change(self):
        roster_path = Path(frappe.get_site_path("private", "openpractice-novitas-synthetic-roster.csv"))
        with roster_path.open("x", encoding="utf-8") as roster_file:
            roster_file.write(SYNTHETIC_ROSTER_CSV)
        self.addCleanup(roster_path.unlink, missing_ok=True)
        roster_config = patch.dict(frappe.conf, {
            "open_practice_novitas_test": 1,
            "open_practice_novitas_roster_mode": "approved-synthetic",
            "open_practice_novitas_roster_approval": {
                "reference": "LOCAL-E2E", "sha256": sha256(roster_path.read_bytes()).hexdigest(),
            },
        })
        roster_config.start()
        self.addCleanup(roster_config.stop)
        frappe.set_user("Administrator")
        self.addCleanup(frappe.set_user, "Administrator")
        settings = frappe.get_single("OpenPractice EDI Settings")
        settings.update({**FLU_SETTINGS, "first_interchange_control": 500_001})
        settings.save()
        biller = frappe.get_doc(
            doctype="User",
            email="openpractice-mvp-biller@example.com",
            first_name="Test Biller",
            user_type="System User",
            send_welcome_email=0,
            roles=[{"role": "OpenPractice Test Biller"}, {"role": "OpenPractice Billing Evidence"}],
        ).insert()
        reviewer = frappe.get_doc(
            doctype="User",
            email="openpractice-mvp-reviewer@example.com",
            first_name="Test Reviewer",
            user_type="System User",
            send_welcome_email=0,
            roles=[{"role": "OpenPractice Test Biller"}],
        ).insert()
        frappe.set_user(biller.name)

        values = {**sample_flu_case("60"), **SYNTHETIC_ALF}
        for field in ("name", "subscriber_ref", "chart_revision"):
            values.pop(field)
        case = frappe.get_doc(doctype="OpenPractice Billing Case", **values).insert()
        self.assertEqual(case.diagnosis_count, 1)
        for field in ("diagnoses", "member_id", "date_of_birth", "patient_first_name"):
            self.assertIsNone(case.meta.get_field(field))
        self.assertFalse(frappe.db.exists("DocType", "OpenPractice Visit"))
        with patch.dict(frappe.conf, {"open_practice_novitas_roster_approval": "LOCAL-E2E"}):
            with self.assertRaisesRegex(frappe.ValidationError, "approval reference and approved CSV SHA-256"):
                case.submit()
        self.assertEqual(case.reload().docstatus, 0)
        case.submit()
        original_roster_digest = load_site_roster().sha256
        self.assertEqual(case.reload().synthetic_roster_sha256, original_roster_digest)
        rows = [{"billing_case": case.name}]
        batch = frappe.get_doc(doctype="OpenPractice Claim Batch", billing_cases=rows).insert()
        with self.assertRaises(frappe.ValidationError):
            download_837p(batch.name)
        revised_roster_csv = SYNTHETIC_ROSTER_CSV.replace("ROSTERTEST", "UPDATED")
        roster_path.write_text(revised_roster_csv, encoding="utf-8")
        with self.assertRaisesRegex(frappe.ValidationError, "does not match the recorded payer approval digest"):
            batch.submit()
        self.assertFalse(batch.reload().phi_snapshot_ref)
        self.assertFalse(batch.file_sha256)
        self.assertFalse(case.reload().claim_batch)
        revised_approval = {
            "reference": "LOCAL-E2E-REVISED", "sha256": sha256(roster_path.read_bytes()).hexdigest(),
        }
        with patch.dict(frappe.conf, {"open_practice_novitas_roster_approval": revised_approval}):
            with self.assertRaisesRegex(frappe.ValidationError, "approved against the current synthetic test roster"):
                batch.reload().submit()
        self.assertFalse(batch.reload().phi_snapshot_ref)
        print("PASS: Payer approval pins the roster bytes and a changed roster needs new case approval")
        roster_path.write_text(SYNTHETIC_ROSTER_CSV, encoding="utf-8")
        frappe.db.set_single_value("OpenPractice EDI Settings", "rendering_npi", "1111111111")
        try:
            with self.assertRaisesRegex(frappe.ValidationError, "rendering NPI has an invalid check digit"):
                batch.submit()
            self.assertFalse(batch.reload().phi_snapshot_ref)
            self.assertFalse(batch.file_sha256)
            self.assertFalse(case.reload().claim_batch)
        finally:
            frappe.db.set_single_value("OpenPractice EDI Settings", "rendering_npi", FLU_SETTINGS["rendering_npi"])
        frappe.db.set_single_value("OpenPractice EDI Settings", "address", "P.O. BOX 200")
        try:
            with self.assertRaisesRegex(frappe.ValidationError, "billing provider's physical street address"):
                batch.submit()
            self.assertEqual(batch.reload().docstatus, 0)
            self.assertFalse(batch.phi_snapshot_ref)
            self.assertFalse(batch.file_sha256)
            self.assertFalse(case.reload().claim_batch)
        finally:
            frappe.db.set_single_value("OpenPractice EDI Settings", "address", FLU_SETTINGS["address"])
        print("PASS: A billing provider P.O. box leaves the claim batch in draft with no frozen evidence")
        response = read_mock_response(case.chart_encounter_ref)
        response["payload"]["conditions"][0]["rank"] = True
        with patch("open_practice.mock_openchart.read_mock_response", return_value=response):
            with self.assertRaisesRegex(frappe.ValidationError, "ranked ICD-10-CM encounter diagnoses"):
                batch.submit()
        self.assertEqual(batch.reload().docstatus, 0)
        self.assertFalse(batch.phi_snapshot_ref)
        self.assertFalse(batch.file_sha256)
        self.assertFalse(case.reload().claim_batch)
        print("PASS: An invalid chart diagnosis rank leaves the claim batch in draft without frozen evidence")
        batch.submit()
        self.assertEqual(batch.interchange_control, "000500001")
        self.assertEqual(case.reload().claim_batch, batch.name)
        self.assertEqual(batch.claim_count, 1)
        self.assertEqual(batch.billing_cases, [])
        self.assertIsNone(batch.meta.get_field("edi_payload"))
        for protected in (
            case.name, case.subscriber_ref, "ROSTERTEST", SYNTHETIC_ROSTER_MBI, "Z23", "HC:G0008",
            # Synthetic 90000000x provider fixtures. See tests/registry/fixture-provenance.md.
            "EXAMPLE ASSISTED LIVING", "100 DEMO ALF WAY", "802240123", "9000000031",
        ):
            self.assertNotIn(protected, batch.frozen_billing)
        self.assertEqual(json.loads(batch.frozen_billing)["synthetic_roster"], {
            "approval_reference": "LOCAL-E2E", "sha256": original_roster_digest,
        })
        self.assertRegex(batch.phi_snapshot_ref, r"^[0-9a-f]{32}$")
        snapshot = frappe.get_doc("OpenPractice Claim PHI Snapshot", batch.phi_snapshot_ref)
        self.assertEqual(snapshot.submission, batch.name)
        frozen = json.loads(batch.frozen_billing)
        for invalid in (
            {"patient": "SYNTHETIC"},
            {"snapshot": batch.phi_snapshot_ref},
            {"synthetic_roster": {**frozen["synthetic_roster"], "patient": "SYNTHETIC"}},
            {"clinical_review_sha256": "SYNTHETIC"},
        ):
            with patch.object(batch, "frozen_billing", json.dumps({**frozen, **invalid})):
                with self.assertRaisesRegex(frappe.ValidationError, "could not be reconstructed"):
                    _read_frozen_pair(batch)
        with self.assertRaises(frappe.PermissionError):
            snapshot.check_permission("read")

        download_837p(batch.name)
        payload = frappe.local.response["filecontent"]
        digest = sha256(payload).hexdigest()
        self.assertEqual(digest, batch.file_sha256)
        self.assertIn(f"CLM*{case.name}*25***60:B:1*".encode("ascii"), payload)
        self.assertIn(b"HI*ABK:Z23~", payload)
        self.assertIn(b"SV1*HC:G0008*25*UN*1***1~", payload)
        self.assertIn(b"NM1*85*2*MEDS RX INC*", payload)
        self.assertTrue(f"NM1*IL*1*ROSTERTEST*EXAMPLE****MI*{SYNTHETIC_ROSTER_MBI}~".encode("ascii") in payload)
        self.assertIn(
            b"NM1*77*2*EXAMPLE ASSISTED LIVING*****XX*9000000031~"
            b"N3*100 DEMO ALF WAY*BUILDING B~N4*DENVER*CO*802240123~LX*1~",
            payload,
        )
        self.assertIn(b"*PI*04112~", payload)
        self.assertIn(b"*1*T*:", payload)

        duplicate = frappe.get_doc(doctype="OpenPractice Claim Batch", billing_cases=rows).insert()
        with self.assertRaises(frappe.ValidationError):
            duplicate.submit()

        frappe.set_user(reviewer.name)
        try:
            batch.check_permission("write")
            batch.portal_reference = "TEST-UNAUTHORIZED-TRANSMISSION"
            # Frappe skips the request-time role check in bench tests.
            with patch.dict(frappe.flags, in_test=False), self.assertRaises(frappe.PermissionError):
                batch.save()
        finally:
            frappe.set_user(biller.name)
        self.assertFalse(batch.reload().portal_reference)
        self.assertFalse(batch.upload_file_sha256)
        self.assertEqual(batch.portal_result, "Awaiting upload")
        self.assertEqual(compare_submitted_diagnoses(case.name), {"status": "awaiting_upload"})
        print("PASS: Test Biller alone cannot record upload evidence.")

        # Exercise mutually exclusive report paths with the same frozen fixture.
        frappe.db.savepoint("ta1_rehearsal")
        try:
            verify_ta1_report_import(self, batch, payload, biller.name, reviewer.name)
        finally:
            frappe.db.rollback(save_point="ta1_rehearsal")
            batch.reload()
        frappe.db.savepoint("rejected_999_rehearsal")
        try:
            verify_rejected_999_report_import(self, batch, payload)
        finally:
            frappe.db.rollback(save_point="rejected_999_rehearsal")
            batch.reload()
        verify_novitas_report_import(self, batch, payload, biller.name, reviewer.name)

        roster_path.write_text(revised_roster_csv, encoding="utf-8")
        with patch.dict(frappe.conf, {"open_practice_novitas_roster_approval": revised_approval}):
            new_roster = load_site_roster()
        new_case = {
            **case.as_dict(),
            "service_facility_address": "200 REVISED DEMO WAY",
            "service_facility_npi": "",
            "synthetic_roster_sha256": new_roster.sha256,
        }
        fresh = build_test_batch(FLU_SETTINGS, [new_case], control_number=500_001, now=now_datetime(), roster=new_roster)
        self.assertIn(b"NM1*IL*1*UPDATED*", fresh)
        self.assertIn(b"NM1*77*2*EXAMPLE ASSISTED LIVING~N3*200 REVISED DEMO WAY*BUILDING B~", fresh)
        download_837p(batch.name)
        self.assertEqual(frappe.local.response["filecontent"], payload)

        original_exporter = x837p.build_segments

        def upgraded_exporter(*args, **kwargs):
            return [segment.replace("BILLING TEST", "UPGRADED BILLER") for segment in original_exporter(*args, **kwargs)]

        with patch.object(x837p, "build_segments", side_effect=upgraded_exporter) as newer:
            fresh = build_test_batch(FLU_SETTINGS, [new_case], control_number=500_001, now=now_datetime(), roster=new_roster)
            self.assertIn(b"UPGRADED BILLER", fresh)
            newer.reset_mock()
            roster_path.unlink()
            with patch.dict(frappe.flags, in_test=False):
                download_837p(batch.name)
            newer.assert_not_called()
        reconstructed = frappe.local.response["filecontent"]
        self.assertEqual(reconstructed, payload)
        self.assertEqual(sha256(reconstructed).hexdigest(), digest)
        self.assertEqual(batch.reload().phi_snapshot_ref, snapshot.name)

        correction = read_mock_response(case.chart_encounter_ref)
        diagnosis = correction["payload"]["conditions"][0]
        diagnosis["version"] = 2
        diagnosis["code"]["code"] = "I10"
        with patch("open_practice.mock_openchart.read_mock_response", return_value=correction):
            self.assertEqual(compare_submitted_diagnoses(case.name), {
                "submitted": ["Z23"], "current": ["I10"], "status": "changed",
            })
        self.assertEqual(batch.reload().file_sha256, digest)
        self.assertEqual(batch.phi_snapshot_ref, snapshot.name)

        frappe.set_user(reviewer.name)
        with patch.dict(frappe.flags, in_test=False), self.assertRaises(frappe.PermissionError):
            compare_submitted_diagnoses(case.name)
        batch.check_permission("read")
        # Exercise the request-time role check that Frappe skips in bench tests.
        with patch.dict(frappe.flags, in_test=False), self.assertRaises(frappe.PermissionError):
            download_837p(batch.name)
        events = frappe.get_all(
            "OpenPractice Reconstruction Event",
            filters={"submission": batch.name},
            fields=["performed_by", "file_sha256"],
        )
        self.assertEqual(len(events), 4)
        self.assertTrue(all(event.performed_by == biller.name and event.file_sha256 == digest for event in events))


def verify_ta1_report_import(checks, batch, payload, biller, reviewer):
    raw_ta1 = response_ta1(payload)
    encoded = b64encode(raw_ta1).decode("ascii")
    with checks.assertRaisesRegex(frappe.ValidationError, "Record the Novitasphere transmission"):
        record_novitas_acknowledgment(batch.name, encoded)
    batch.portal_reference = "TEST-TRANSMISSION-TA1"
    with patch.dict(frappe.flags, in_test=False):
        batch.save()

    other = raw_ta1.replace(f"TA1*{batch.interchange_control}*".encode(), b"TA1*999999999*", 1)
    with checks.assertRaisesRegex(frappe.ValidationError, "control number, date and time"):
        record_novitas_acknowledgment(batch.name, b64encode(other).decode("ascii"))
    checks.assertEqual(batch.reload().portal_result, "Awaiting acknowledgments")

    frappe.set_user(reviewer)
    try:
        with patch.dict(frappe.flags, in_test=False), checks.assertRaises(frappe.PermissionError):
            record_novitas_acknowledgment(batch.name, encoded)
    finally:
        frappe.set_user(biller)

    receipt = record_novitas_acknowledgment(batch.name, encoded)
    checks.assertEqual((receipt["kind"], receipt["status"], receipt["scope"], receipt["portal_result"]),
                       ("TA1", "Rejected", "interchange", "Rejected"))
    checks.assertEqual(record_novitas_acknowledgment(batch.name, encoded), receipt)
    checks.assertEqual((batch.reload().interchange_error_code, batch.file_ack, batch.claim_ack),
                       ("024", "Not generated", "Not generated"))
    for incompatible in (response_999(payload), response_277(payload)):
        with checks.assertRaisesRegex(frappe.ValidationError, "cannot accompany"):
            record_novitas_acknowledgment(batch.name, b64encode(incompatible).decode("ascii"))
    [evidence] = frappe.get_all(
        "OpenPractice Claim Acknowledgment", filters={"submission": batch.name},
        fields=["name", "report_base64", "portal_reference", "outbound_sha256", "report_sha256", "recorded_by"],
    )
    checks.assertEqual((evidence.report_base64, evidence.report_sha256), (encoded, sha256(raw_ta1).hexdigest()))
    checks.assertEqual((evidence.portal_reference, evidence.outbound_sha256, evidence.recorded_by),
                       (batch.portal_reference, sha256(payload).hexdigest(), biller))
    with checks.assertRaises(frappe.PermissionError):
        frappe.get_doc("OpenPractice Claim Acknowledgment", evidence.name).check_permission("read")
    print("PASS: A matching rejected TA1 retained the original report and stopped downstream acknowledgments.")


def verify_rejected_999_report_import(checks, batch, payload):
    batch.portal_reference = "TEST-TRANSMISSION-REJECTED-999"
    batch.save()
    raw = response_999(payload, code="R", transaction=True)
    encoded = b64encode(raw).decode("ascii")
    receipt = record_novitas_acknowledgment(batch.name, encoded)
    checks.assertEqual((receipt["kind"], receipt["status"], receipt["portal_result"]),
                       ("999", "Rejected", "Rejected"))
    checks.assertEqual(record_novitas_acknowledgment(batch.name, encoded), receipt)
    checks.assertEqual((batch.reload().file_ack, batch.claim_ack), ("Rejected", "Not generated"))
    with checks.assertRaisesRegex(frappe.ValidationError, "Record the matching accepted 999"):
        record_novitas_acknowledgment(batch.name, b64encode(response_277(payload)).decode("ascii"))
    [evidence] = frappe.get_all(
        "OpenPractice Claim Acknowledgment", filters={"submission": batch.name},
        fields=["name", "report_type", "report_base64", "portal_reference", "outbound_sha256", "report_sha256"],
    )
    checks.assertEqual((evidence.report_type, evidence.report_base64, evidence.report_sha256),
                       ("999", encoded, sha256(raw).hexdigest()))
    checks.assertEqual((evidence.portal_reference, evidence.outbound_sha256),
                       (batch.portal_reference, sha256(payload).hexdigest()))

    frappe.db.set_value(batch.doctype, batch.name, "claim_ack", "Pending", update_modified=False)
    ack_type = "OpenPractice Claim Acknowledgment"
    frappe.db.set_value(ack_type, evidence.name, "report_base64", "", update_modified=False)
    try:
        close_historical_rejections()
        checks.assertEqual(batch.reload().claim_ack, "Pending")
    finally:
        frappe.db.set_value(ack_type, evidence.name, "report_base64", encoded, update_modified=False)
    close_historical_rejections()
    close_historical_rejections()
    checks.assertEqual((batch.reload().file_ack, batch.claim_ack), ("Rejected", "Not generated"))
    checks.assertEqual(record_novitas_acknowledgment(batch.name, encoded), receipt)
    print("PASS: The registry migration updated verified historical 999 rejections without changing either digest.")
    print("PASS: A rejected 999 retained its exact report and showed the 277CA as not generated.")


def verify_novitas_report_import(checks, batch, payload, biller, reviewer):
    digest = sha256(payload).hexdigest()
    def record(raw):
        return record_novitas_acknowledgment(batch.name, b64encode(raw).decode("ascii"))

    ack_999 = response_999(payload)
    ack_277 = response_277(payload, receiver_rejection=True, provider_rejection=True,
                           provider_tax_id=FLU_SETTINGS["tax_id"])
    with checks.assertRaisesRegex(frappe.ValidationError, "Record the Novitasphere transmission"):
        record(ack_999)
    snapshot_type = "OpenPractice Claim PHI Snapshot"
    frozen = frappe.db.get_value(snapshot_type, batch.phi_snapshot_ref, "frozen_phi")
    altered = frozen.replace("ROSTERTEST", "DRIFTED")
    checks.assertNotEqual(altered, frozen)
    frappe.db.set_value(snapshot_type, batch.phi_snapshot_ref, "frozen_phi", altered)
    try:
        batch.portal_reference = "TEST-TRANSMISSION-01"
        with checks.assertRaisesRegex(frappe.ValidationError, "does not match its release digest"):
            batch.save()
        batch.reload()
        checks.assertFalse(batch.portal_reference)
        checks.assertFalse(batch.upload_file_sha256)
        checks.assertEqual(batch.portal_result, "Awaiting upload")
    finally:
        frappe.db.set_value(snapshot_type, batch.phi_snapshot_ref, "frozen_phi", frozen)
    batch.portal_reference = "TEST-TRANSMISSION-01"
    batch.file_ack = batch.claim_ack = "Accepted"
    with patch.dict(frappe.flags, in_test=False):
        batch.save()
    checks.assertEqual((batch.file_ack, batch.claim_ack), ("Pending", "Pending"))
    checks.assertEqual(batch.upload_file_sha256, digest)
    checks.assertEqual(batch.portal_result, "Awaiting acknowledgments")
    print("PASS: Desk refused upload evidence for altered frozen bytes and saved it after restoring the release.")
    frappe.db.set_value(batch.doctype, batch.name, {
        "file_ack": "Accepted", "claim_ack": "Accepted", "portal_result": "Accepted",
    })
    archive_manual_acks()
    archive_manual_acks()
    batch.reload()
    checks.assertEqual((batch.file_ack, batch.claim_ack), ("Pending", "Pending"))
    checks.assertEqual(json.loads(batch.legacy_ack_status), {
        "file_ack": "Accepted", "claim_ack": "Accepted", "portal_result": "Accepted",
    })
    with checks.assertRaisesRegex(frappe.ValidationError, "Record the matching accepted 999"):
        record(ack_277)
    with checks.assertRaisesRegex(frappe.ValidationError, "999 group does not match"):
        record(ack_999.replace(f"AK1*HC*{int(batch.interchange_control)}".encode(), b"AK1*HC*1"))
    frappe.set_user(reviewer)
    with patch.dict(frappe.flags, in_test=False), checks.assertRaises(frappe.PermissionError):
        record(ack_999)
    frappe.set_user(biller)
    with checks.assertRaisesRegex(frappe.ValidationError, "does not match the Colorado test trading partners"):
        record(mismatched_report_isa_party(ack_999, 6))
    checks.assertEqual((batch.reload().file_ack, batch.claim_ack), ("Pending", "Pending"))
    checks.assertFalse(frappe.db.exists("OpenPractice Claim Acknowledgment", {"submission": batch.name}))

    received = record(ack_999)
    checks.assertEqual(received["portal_result"], "Awaiting acknowledgments")
    checks.assertEqual(record(ack_999), received)
    with checks.assertRaisesRegex(frappe.ValidationError, "does not match the Colorado test trading partners"):
        record(mismatched_report_isa_party(response_277(payload), 8))
    checks.assertEqual((batch.reload().file_ack, batch.claim_ack), ("Accepted", "Pending"))
    checks.assertEqual(
        frappe.db.count("OpenPractice Claim Acknowledgment", {"submission": batch.name}), 1,
    )
    print("PASS: Incorrect interchange parties left the Colorado reports pending and saved no invalid evidence.")
    claims = {row[1] for row in x837p.parse(payload.decode("ascii")) if row[0] == "CLM"}
    with checks.assertRaisesRegex(frappe.ValidationError, "service-line rejection conflicts with claim acceptance"):
        record(response_277(payload, service_rejected=claims))
    checks.assertEqual(batch.reload().claim_ack, "Pending")
    checks.assertFalse(frappe.db.exists(
        "OpenPractice Claim Acknowledgment", {"submission": batch.name, "report_type": "277CA"},
    ))
    print("PASS: A service-line rejection cannot be imported as claim acceptance.")
    with checks.assertRaisesRegex(frappe.ValidationError, "cannot accompany"):
        record(response_ta1(payload))
    file_evidence_name = frappe.db.get_value(
        "OpenPractice Claim Acknowledgment", {"submission": batch.name, "report_type": "999"}, "name",
    )
    for damaged in ("", "invalid base64", b64encode(response_999(payload, transaction=True)).decode("ascii")):
        frappe.db.set_value("OpenPractice Claim Acknowledgment", file_evidence_name, "report_base64", damaged)
        try:
            with checks.assertRaisesRegex(frappe.ValidationError, "saved acknowledgment evidence is inconsistent"):
                record(ack_999)
            with checks.assertRaisesRegex(frappe.ValidationError, "saved acknowledgment evidence is inconsistent"):
                record(ack_277)
            checks.assertEqual(batch.reload().claim_ack, "Pending")
        finally:
            frappe.db.set_value(
                "OpenPractice Claim Acknowledgment", file_evidence_name, "report_base64",
                b64encode(ack_999).decode("ascii"),
            )
    with checks.assertRaisesRegex(frappe.ValidationError, "already has different evidence"):
        record(response_999(payload, transaction=True))
    with checks.assertRaisesRegex(frappe.ValidationError, "billing provider does not match"):
        record(response_277(payload, receiver_rejection=True, provider_rejection=True,
                            provider_tax_id="111111111"))
    checks.assertEqual(batch.reload().claim_ack, "Pending")
    rejected = record(ack_277)
    checks.assertEqual((rejected["kind"], rejected["status"], rejected["scope"], rejected["portal_result"]),
                       ("277CA", "Rejected", "transaction", "Rejected"))
    checks.assertEqual(record(ack_277), rejected)
    batch.reload()
    checks.assertEqual((batch.file_ack, batch.claim_ack), ("Accepted", "Rejected"))
    filters = {"submission": batch.name, "portal_reference": batch.portal_reference, "outbound_sha256": digest}
    evidence = frappe.get_all("OpenPractice Claim Acknowledgment", filters=filters,
                              fields=["name", "report_type", "report_sha256", "recorded_by", "status", "scope"])
    checks.assertEqual({item.report_type: item.report_sha256 for item in evidence},
                     {"999": sha256(ack_999).hexdigest(), "277CA": sha256(ack_277).hexdigest()})
    checks.assertEqual({item.report_type: (item.status, item.scope) for item in evidence},
                       {"999": ("Accepted", "group"), "277CA": ("Rejected", "transaction")})
    for item in evidence:
        checks.assertEqual(item.recorded_by, biller)
        stored = frappe.db.get_value("OpenPractice Claim Acknowledgment", item.name, "report_base64")
        expected = ack_999 if item.report_type == "999" else ack_277
        checks.assertEqual(stored, b64encode(expected).decode("ascii"))
        with checks.assertRaises(frappe.PermissionError):
            frappe.get_doc("OpenPractice Claim Acknowledgment", item.name).check_permission("read")
    claim_evidence = next(item for item in evidence if item.report_type == "277CA")
    frappe.db.set_value("OpenPractice Claim Acknowledgment", claim_evidence.name, "status", "Accepted")
    try:
        with checks.assertRaisesRegex(frappe.ValidationError, "saved acknowledgment evidence is inconsistent"):
            batch.reload().save()
        checks.assertEqual(batch.reload().portal_result, "Rejected")
    finally:
        frappe.db.set_value("OpenPractice Claim Acknowledgment", claim_evidence.name, "status", "Rejected")
    checks.assertEqual(record(ack_277), rejected)
