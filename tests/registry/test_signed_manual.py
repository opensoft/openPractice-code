"""Authenticated capability results for EB-17. All chart and service data are synthetic."""

from importlib import import_module
import json
from pathlib import Path
from secrets import token_bytes
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch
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
