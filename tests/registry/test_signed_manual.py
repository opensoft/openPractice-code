"""Authenticated capability results for EB-17. All chart and service data are synthetic."""

from copy import deepcopy
from importlib import import_module
import json
from pathlib import Path
from secrets import token_bytes
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch
from uuid import uuid4

from open_practice import manual_charge, signed_visits
from open_practice.clinical_facts import Receiver
from open_practice.ehr_wire import Channel, CONTRACT, PINS
from open_practice.registry.transport import ApiFault
from signed_site_fixture import SiteReview
import test_documentation as documentation
import test_manual_release as manual


REF = "synthetic-encounter-1"
SUB = "BILLING-TEST-000001"


class SignedManualTests(TestCase):
    def setUp(self):
        h = self.h = manual.ManualReleaseTests()
        self.addCleanup(h.doCleanups)
        h.setUp()
        h.case.update(manual_visit_ref=REF, chart_encounter_ref=REF)
        self.peer = Channel("SYN", "openchart-test", "openpractice-test", str(uuid4()), "SYN-P",
                            SUB, token_bytes(32), lambda: "active", "2.0", PINS["2.0"])
        source = Path(self.enterContext(TemporaryDirectory())) / "practice.sqlite"
        Receiver(self.peer, source)
        self.site = SiteReview(h, self.peer, source)
        self.site.link["billing_visits"] = {REF: dict(service_date=h.case.service_date)}
        h.site.conf[manual_charge.MODE] = "linked"
        self.api = import_module("open_practice.ehr_site")
        self.enterContext(patch.object(self.api, "locked", return_value=self.site.gate))
        self.read = self.enterContext(patch.object(self.api, "exchange", side_effect=self.exchange))
        self.enterContext(patch("open_practice.mock_openchart.unsupported_visit",
                                side_effect=AssertionError("mock fallback")))
        self.supported = False
        self.result = "capability.result"

    def exchange(self, cfg, uid, version, packet):
        self.assertEqual((uid, version), (self.peer.link, self.peer.version))
        query = self.peer.unpack("read", packet)
        self.assertEqual(set(query), {"nonce", "encounter"})
        self.assertIsNone(query["encounter"])
        payload = (dict(billable_facts_supported=self.supported) if self.result == "capability.result"
                   else dict(result="no_billable_facts"))
        return self.peer.pack("response/" + query["nonce"], dict(
            contract=CONTRACT, contract_version=version, message_id=str(uuid4()), issued_at="2026-12-01T12:00:00Z",
            issuer=self.peer.chart, link_id=uid, subject=self.peer.subject, message_type=self.result, payload=payload,
        ))

    def test_manual_unsupported_is_rechecked_then_retained_after_upgrade(self):
        h = self.h
        h.draft()
        self.assertEqual(h.case.manual_reason, "capability_unsupported")
        self.assertFalse(h.case.chart_revision)
        self.assertEqual(h.case.manual_actor, h.site.session.user)
        self.supported = True
        with self.assertRaises(ValueError):
            h.submit()
        self.supported = False
        h.submit()
        self.assertEqual(self.read.call_count, 3)
        self.supported = True
        h.release()
        self.assertEqual(json.loads(h.snapshot.manual_provenance)[h.case.name], manual_charge.approved(h.case).provenance())
        self.assertIn(b"SV1*HC:G0008", h.download())
        self.assertEqual(self.read.call_count, 3)

    def test_stale_admission_revocation_and_timeout_block_entry(self):
        self.site.gate.version.side_effect = ValueError("reads_paused")
        with self.assertRaises(ValueError):
            self.h.draft()
        self.site.gate.version.side_effect = None
        self.site.link["billing_access"] = "revoked"
        with self.assertRaises(ValueError):
            self.h.draft()
        self.read.assert_not_called()
        self.site.link["billing_access"] = "active"
        self.site.gate.current.side_effect = ValueError("stale_checkpoint")
        with self.assertRaises(ValueError):
            self.h.draft()
        self.site.gate.current.side_effect = None
        self.read.side_effect = TimeoutError("private details")
        with self.assertRaisesRegex(ValueError, "^Verify the linked visit"):
            self.h.draft()
        self.assertFalse(self.h.case.manual_digest)

    def test_wrong_result_malformed_and_unauthenticated_replies_never_allow_manual(self):
        self.result = "facts.result"
        with self.assertRaises(ValueError):
            self.h.draft()
        self.result = "capability.result"
        self.supported = 0
        with self.assertRaises(ValueError):
            self.h.draft()
        self.supported = False
        self.read.side_effect = lambda *a: self.exchange(*a) + b" "
        with self.assertRaises(ValueError):
            self.h.draft()
        self.assertFalse(self.h.case.manual_digest)

    def test_link_and_operator_are_rechecked_before_result_is_used(self):
        def change(*args):
            reply = self.exchange(*args)
            self.site.link["billing_access"] = "revoked"
            return reply
        self.read.side_effect = change
        with self.assertRaises(ValueError):
            self.h.draft()
        self.site.link["billing_access"] = "active"
        self.site.cfg["operators"].clear()
        with self.assertRaises(ValueError):
            self.h.draft()
        self.assertEqual(self.read.call_count, 1)

    def test_unmapped_wrong_date_subscriber_or_session_never_queries_peer(self):
        h = self.h
        for field, value in (("service_date", "2026-11-21"), ("subscriber_ref", "BILLING-TEST-000002"),
                             ("manual_visit_ref", "other")):
            with self.subTest(field=field), patch.dict(h.case, {field: value}), self.assertRaises(ValueError):
                h.draft()
        self.site.link["billing_visits"][REF]["appointment_id"] = "mapped"
        with self.assertRaises(ValueError):
            h.draft()
        self.site.link.pop("billing_visits")
        with self.assertRaises(ValueError):
            h.draft()
        self.read.assert_not_called()

    def test_signed_manual_needs_clinician_finality_even_after_capability_check(self):
        self.h.case.manual_final = 0
        with self.assertRaisesRegex(ValueError, "Confirm final"):
            self.h.draft()
        self.assertFalse(self.h.case.manual_digest)

    def test_replacing_link_during_capability_check_denies_manual_entry(self):
        original = self.site.link
        for change in (dict(patient="other"), dict(billing_access="revoked")):
            def replace_link(*args):
                packet = self.exchange(*args)
                self.site.cfg["links"][self.peer.link] = dict(original, **change)
                return packet
            self.site.cfg["links"][self.peer.link] = original
            self.read.side_effect = replace_link
            with self.assertRaises(ValueError):
                self.h.draft()
        self.assertFalse(self.h.case.manual_digest)

    def test_invalid_visit_map_is_a_controlled_refusal(self):
        for bad in (None, {REF: None}, {REF: []}):
            self.site.link["billing_visits"] = bad
            with self.assertRaises(ValueError):
                signed_visits.requires_session(REF)
            with self.assertRaises(ValueError):
                self.h.draft()
        self.read.assert_not_called()


class SignedSessionTests(TestCase):
    def setUp(self):
        h = self.h = documentation.SignedHandoffTest()
        self.addCleanup(h.doCleanups)
        h.setUp()
        h.site.local.site = "practice.localhost"
        self.uid = str(uuid4())
        self.visit = dict(**h.scope, appointment_id=h.source, service_date=h.visit.day, patient_id="patient")
        self.link = dict(encounters=[REF], patient="chart-patient", subscriber=SUB, billing_access="active",
                         billing_visits={REF: self.visit})
        h.site.conf.pop("open_practice_mock_unsigned_encounters")
        h.site.conf.update(open_practice_manual_charge_entry="linked", ehr_exchange=dict(
            role="practice", local_site=h.site.local.site, peer_site="chart.localhost", practice="practice",
            tenant="synthetic", chart="chart", integration_user="service", operator_role="OpenPractice Test Biller",
            operators={h.site.session.user: "operator"}, links={self.uid: self.link}, transport_key=token_bytes(32).hex(),
        ))
        self.check = self.enterContext(patch.object(
            documentation.desk_billing.signed_visits, "capability", return_value=(REF, False),
        ))
        self.enterContext(patch.object(documentation.desk_billing, "documentation_hold",
                                       side_effect=AssertionError("rehearsal read")))

    def prepare(self):
        return documentation.sessions.prepare_mock_billing(self.h.selected, "clinic", "signed")

    def test_stale_signed_route_blocks_preparation_before_capability_read(self):
        self.assertTrue(self.h.wrap()["can_prepare_mock_billing"])
        fresh = deepcopy(self.h.site.conf)
        fresh["ehr_exchange"]["links"][self.uid]["billing_access"] = "revoked"
        self.h.site.get_site_config.side_effect = lambda: fresh
        row = self.h.reload_visit()
        self.assertFalse(row["ready_for_billing"])
        self.assertTrue(row["billing_check_required"])
        self.assertNotIn("can_prepare_mock_billing", row)
        self.assertNotIn("filing_clock", row)
        with self.assertRaises(ApiFault) as held:
            self.prepare()
        self.assertEqual((held.exception.status, held.exception.code), (409, "action_held"))
        self.check.assert_not_called()
        self.assertIsNone(self.h.case)

    def test_wrapped_visit_only_checks_support_on_explicit_prepare(self):
        h = self.h
        for row in (h.wrap(), h.reload_visit()):
            self.assertTrue(row["can_prepare_mock_billing"])
            self.assertFalse(row["ready_for_billing"])
            self.assertTrue(row["billing_check_required"])
        self.check.assert_not_called()
        self.assertEqual(self.prepare()["billing_case_id"], h.case.name)
        self.check.assert_called_once_with(h.source, None, SUB, h.visit.day)
        self.assertEqual((h.case.charge_source, h.case.chart_encounter_ref, h.case.charges), ("Manual", REF, []))
        self.assertTrue(h.reload_visit()["manual_billing"])
        self.assertEqual(self.prepare()["billing_case_id"], h.case.name)
        self.check.return_value = REF, True
        with self.assertRaises(ApiFault):
            self.prepare()
        h.case.insert.assert_called_once()

    def test_new_supported_visit_uses_chart_and_infers_no_charge(self):
        self.h.wrap()
        self.check.return_value = REF, True
        self.prepare()
        self.assertEqual(self.h.case.charge_source, "Chart")
        self.assertEqual(self.h.case.charges, [])
        self.assertEqual(self.h.audit.call_args.kwargs["reason_code"], "signed_chart")

    def test_pending_clock_is_scoped_to_the_exact_visit_and_does_not_authorize_billing(self):
        h = self.h
        h.site.conf["open_practice_test_filing_deadlines"] = {
            h.source: "2026-12-01T03:00:00-07:00", "another": "2026-12-03T03:00:00-07:00",
        }
        from datetime import datetime, timezone

        render = documentation.sessions.filing_clock
        now = datetime(2026, 12, 1, 9, 59, 58, tzinfo=timezone.utc)
        with patch.object(documentation.sessions, "filing_clock", side_effect=lambda due: render(due, now=now)):
            wrapped = h.wrap()
            self.assertNotIn("filing_clock", h.audit.call_args.kwargs["after"])
            self.assertEqual(wrapped["filing_clock"], {"deadline_at": "2026-12-01T10:00:00Z", "remaining_seconds": 2})
            self.assertNotIn("documentation_hold", wrapped)
            now = datetime(2026, 12, 1, 10, 0, 1, tzinfo=timezone.utc)
            row = h.reload_visit()
        self.assertEqual(row["filing_clock"]["remaining_seconds"], 0)
        self.assertFalse(row["ready_for_billing"])
        self.assertTrue(row["can_prepare_mock_billing"])
        self.check.assert_not_called()
        self.assertIsNone(h.case)
        with patch.dict(self.visit, office_id="foreign"):
            self.assertNotIn("filing_clock", h.reload_visit())
        with patch.dict(self.link, billing_access="revoked"):
            self.assertNotIn("filing_clock", h.reload_visit())
        with patch.object(documentation.sessions, "_can_read_patient", return_value=False):
            self.assertNotIn("filing_clock", h.reload_visit())
        self.check.assert_not_called()
        self.prepare()
        self.assertNotIn("filing_clock", h.reload_visit())

    def test_pending_check_with_unknown_deadline_has_no_invented_time(self):
        h = self.h
        h.wrap()
        for invalid in (None, {}, [], {h.source: "2026-11-20"}, {h.source: "bad"}):
            with patch.dict(h.site.conf, open_practice_test_filing_deadlines=invalid):
                row = h.reload_visit()
                self.assertEqual(row["filing_clock"], {"deadline_at": None, "remaining_seconds": None})
                self.assertNotIn("documentation_hold", row)
                self.assertTrue(row["can_prepare_mock_billing"])
        self.check.assert_not_called()
        self.check.return_value = REF, True
        self.prepare()
        self.assertNotIn("filing_clock", h.reload_visit())

    def test_wrong_patient_office_date_or_duplicate_mapping_is_hidden(self):
        h = self.h
        h.wrap()
        for field in self.visit:
            with self.subTest(field=field), patch.dict(self.visit, {field: "wrong"}):
                self.assertNotIn("can_prepare_mock_billing", h.reload_visit())
        with patch.dict(self.link["billing_visits"], other=self.visit):
            self.assertNotIn("can_prepare_mock_billing", h.reload_visit())
        self.link["billing_access"] = "revoked"
        self.assertNotIn("can_prepare_mock_billing", h.reload_visit())
        self.check.assert_not_called()

    def test_approved_unbatched_chart_stays_local_on_reload(self):
        self.h.wrap()
        self.check.return_value = REF, True
        self.prepare()
        self.h.case.docstatus = 1
        self.check.side_effect = AssertionError("passive capability call")
        self.assertEqual(self.h.reload_visit()["billing_case_id"], self.h.case.name)

    def test_insert_validation_failure_is_a_held_action(self):
        class ValidationError(Exception):
            pass

        self.h.wrap()
        self.h.site.ValidationError = ValidationError
        def reject(*args, **values):
            doc = self.h.get_document(*args, **values)
            doc.insert.side_effect = ValidationError("private details")
            return doc
        self.h.site.get_doc.side_effect = reject
        self.h.audit.reset_mock()
        with self.assertRaises(ApiFault) as caught:
            self.prepare()
        self.assertEqual((caught.exception.status, caught.exception.code), (409, "action_held"))
        self.h.site.clear_messages.assert_called_once_with()
        self.h.audit.assert_not_called()

    def test_ambiguous_encounter_cannot_be_listed_or_sent_to_the_peer(self):
        h = self.h
        h.wrap()
        cfg = h.site.conf["ehr_exchange"]
        other = dict(self.visit, appointment_id="other")
        cfg["links"][str(uuid4())] = dict(self.link, encounters=[], billing_visits={REF: other})
        rows = [dict(appointment_id=source, day=h.visit.day, patient_id="patient") for source in (h.source, "other")]
        self.assertEqual(signed_visits.listed_encounters(rows, {"patient": SUB}, "clinic", "office"), {})
        for source in (h.source, "other"):
            with self.assertRaises(ValueError):
                signed_visits.mapped_encounter(source, SUB, h.visit.day, ("clinic", "office", "patient"))
        self.check.assert_not_called()

    def test_status_requires_admitted_office_and_unrevoked_mapping(self):
        from open_practice import ehr_handoff
        from open_practice.handoff_wire import PIN

        h = self.h
        row = h.wrap()
        cfg = h.site.conf["ehr_exchange"]
        cfg.update(documentation_status_pin=PIN, handoff_enabled=True)
        apply = documentation.sessions.apply_documentation_status
        with patch.object(ehr_handoff, "_request") as send:
            for setting in (None, ["other", "office"], ["clinic", "other"]):
                if setting:
                    cfg["handoff_office"] = setting
                apply(h.scope, "clinic", row)
                self.assertIn("filing_clock", row)
                self.assertNotIn("documentation_hold", row)
            cfg["handoff_office"] = ["clinic", "office"]
            h.site.db.sql.return_value = [(self.uid,)]
            apply(h.scope, "clinic", row)
            self.assertIn("filing_clock", row)
            send.assert_not_called()

    def test_native_enrollment_is_scoped_to_one_office(self):
        from open_practice import ehr_handoff
        from open_practice.handoff_wire import PIN

        h = self.h
        h.wrap()
        cfg = h.site.conf["ehr_exchange"]
        cfg.update(documentation_status_pin=PIN, handoff_enabled=True)
        with patch.object(ehr_handoff, "_request") as send:
            for invalid in (None, [], ["clinic", ""], ["clinic", 12]):
                cfg["handoff_office"] = invalid
                with self.assertRaises(ApiFault):
                    documentation.sessions.prepare_documentation_status(h.selected, "clinic")
                self.assertIsNone(h.case)
            cfg["handoff_office"] = ["clinic", "other"]
            self.assertIsNone(documentation.sessions.prepare_documentation_status(h.selected, "clinic"))
            self.check.return_value = REF, True
            self.prepare()
            self.assertEqual(h.case.charge_source, "Chart")
            send.assert_not_called()

    def test_native_unsigned_and_missing_status_block_even_manual_prepare(self):
        from open_practice import ehr_handoff
        from open_practice.handoff_wire import PIN

        h = self.h
        h.site.conf["ehr_exchange"].update(documentation_status_pin=PIN, handoff_enabled=True,
                                            handoff_office=["clinic", "office"])
        h.site.conf["open_practice_test_filing_deadlines"] = {h.source: "2000-01-01T00:00:00Z"}
        row = h.wrap()
        sessions = documentation.sessions

        def status(cfg, action, body, **options):
            self.assertEqual((action, body["pin"]), ("status", PIN))
            return "1" * 32, dict({k: v for k, v in body.items() if k != "pin"}, request="1" * 32, status=state)

        with patch.object(ehr_handoff, "_request", side_effect=status):
            state = "unsigned"
            sessions.apply_documentation_status(h.scope, "clinic", row)
            self.assertEqual(row["documentation_hold"]["status"], "unsigned")
            self.assertNotIn("can_prepare_mock_billing", row)
            for state in ("unsigned", "unavailable", "withdrawn", "invalid"):
                with self.assertRaises(ApiFault) as held:
                    sessions.prepare_documentation_status(h.selected, "clinic")
                self.assertEqual((held.exception.status, held.exception.code), (409, "action_held"))
            with self.assertRaises(ApiFault):
                self.prepare()
            self.check.assert_not_called()
            self.assertIsNone(h.case)
            state = "final"
            prepared = sessions.prepare_documentation_status(h.selected, "clinic")
            self.assertFalse(h.site.db.get_value.call_args.kwargs["for_update"])
            with self.assertRaises(ApiFault):
                sessions.prepare_mock_billing(h.selected, "clinic", "drift", prepared=dict(prepared, day="other"))
            self.assertIsNone(h.case)
            self.check.return_value = REF, True
            sessions.prepare_mock_billing(h.selected, "clinic", "fresh", prepared=prepared)
            h.case.insert.assert_called_once()

    def test_slow_chart_cannot_restart_a_full_timeout_for_every_visit(self):
        from open_practice import ehr_handoff
        from open_practice.handoff_wire import LINK_PIN, PIN

        h = self.h
        h.site.conf["ehr_exchange"].update(documentation_status_pin=PIN, handoff_enabled=True,
                                            handoff_office=["clinic", "office"],
                                            patient_link_pin=LINK_PIN, link_key=token_bytes(32).hex())
        rows = []
        for i in range(20):
            ref, source = f"delay-{i}", f"appointment-{i}"
            self.link["encounters"].append(ref)
            self.link["billing_visits"][ref] = dict(self.visit, appointment_id=source)
            rows.append(dict(stage="wrapped", mode="in-person", day=h.visit.day, time=h.visit.slot,
                             appointment_id=source, patient_id="patient"))
        h.site.db.sql.return_value = []
        with patch.object(ehr_handoff, "exchange", side_effect=TimeoutError) as peer:
            documentation.sessions._apply_billing_status(rows, "clinic", "office")
            peer.assert_not_called()
            queries = h.site.db.sql.call_count
            documentation.sessions.apply_documentation_status(h.scope, "clinic", {"sessions": rows})
            self.assertEqual(h.site.db.sql.call_count, queries + 1)
        self.assertEqual(peer.call_count, 1)
        self.assertLessEqual(sum(peer.call_args.kwargs["timeout"]), 3)
        self.assertTrue(all(r["billing_check_required"] and not r["ready_for_billing"] for r in rows))
        self.assertTrue(all("filing_clock" in r and "documentation_hold" not in r for r in rows))
        self.check.assert_not_called()

    def test_large_listing_batches_revocations_and_preserves_ambiguity(self):
        h = self.h
        other_uid = str(uuid4())
        other = dict(self.link, encounters=[], billing_visits={})
        h.site.conf["ehr_exchange"]["links"][other_uid] = other
        rows = []
        for i in range(100):
            ref, source = f"signed-{i}", f"visit-{i}"
            link = other if i == 99 else self.link
            link["encounters"].append(ref)
            link["billing_visits"][ref] = dict(self.visit, appointment_id=source)
            rows.append(dict(stage="wrapped", mode="in-person", day=h.visit.day, time=h.visit.slot,
                             appointment_id=source, patient_id="patient"))
        other["encounters"].append("signed-1")
        other["billing_visits"]["duplicate"] = dict(self.visit, appointment_id="visit-2")
        h.site.db.sql.side_effect = lambda sql, *a, **kw: [(other_uid,)] if "ehr_revoked" in sql else []
        documentation.sessions._apply_billing_status(rows, "clinic", "office")
        from open_practice.ehr_admission import pair_id
        self.assertEqual(h.site.db.sql.call_count, 2)
        query, values = h.site.db.sql.call_args_list[0].args
        self.assertIn("FROM ehr_revoked WHERE pair=%s AND uid IN (%s, %s)", query)
        self.assertEqual(values, (pair_id(h.site.conf["ehr_exchange"]), *sorted([other_uid, self.uid])))
        self.assertEqual([i for i, row in enumerate(rows) if not row.get("can_prepare_mock_billing")], [1, 2, 99])
        self.check.assert_not_called()
