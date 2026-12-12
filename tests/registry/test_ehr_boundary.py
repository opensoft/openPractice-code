"""EB-10 to EB-12. Exercise both contracts using synthetic, in-process transports."""

from copy import deepcopy
from dataclasses import replace
import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from unittest import TestCase, skipUnless
from unittest.mock import patch

from open_practice.clinical_handoff import read_final_visit
from open_practice.ehr_contract import EhrRefusal, load_validator, require_version
from open_practice.mock_openchart import MockClinicalPeer
from open_practice.registry.ehr_link import DIGEST
from ehr_correction_fixture import CorrectionTrial


LINK = os.getenv("RATIFIED_PATIENT_LINK_SCHEMA")
FACTS = os.getenv("RATIFIED_CLINICAL_FACTS_SCHEMA")
PRIVATE = "Synthetic Private 1987-10-21 555-0100 name@example.invalid"
PATIENT = "patient-1"
VISIT = "OC-MOCK-FLU-000001"
LOG = "open_practice.ehr_contract"


@skipUnless(LINK and FACTS, "requires both pinned EHR schemas")
class BoundaryTests(TestCase):
    def setUp(self):
        folder = self.enterContext(TemporaryDirectory())
        self.t = CorrectionTrial(Path(folder), LINK)
        self.addCleanup(self.t.close)
        self.enterContext(self.t.registry())
        self.chart = self.t.chart
        self.key = self.t.link(self.chart)
        self.access = self.chart.access(PATIENT)
        self.service = self.t.corrections()
        self.request = self.chart.request(self.key, {"legal_name": {"family": "Synthetic"}})
        sys.modules["frappe"].conf = {"open_practice_novitas_test": 1}
        self.peer = MockClinicalPeer(VISIT, True)
        self.link = self.peer.active_billing_session().link

    def receive(self, message):
        return self.service.receive(message, access=self.access)

    def read(self):
        return read_final_visit(self.peer, self.link, VISIT, FACTS)

    def assert_rejected(self, message, code="schema_invalid"):
        before = self.t.links.db.total_changes
        with self.assertLogs(LOG, level="WARNING") as log:
            ack = self.receive(message)
        self.assertEqual(self.t.links.db.total_changes, before)
        self.assertTrue(load_validator(LINK, DIGEST).is_valid(ack))
        self.assertEqual(ack["message_type"], "correction.ack")
        self.assertEqual(ack["link_id"], self.key)
        self.assertEqual(ack["correlation_id"], message["message_id"])
        self.assertEqual(ack["payload"], {"request_id": self.request["payload"]["request_id"],
                                          "result": "rejected", "reject_reason": code})
        self.assertEqual(len(log.records), 1)
        record, = log.records
        self.assertEqual(json.loads(record.getMessage()), {
            "message_id": message["message_id"], "link_id": self.key, "reject_reason": code,
        })
        self.assertIsNone(record.exc_info)
        self.assertNotIn(PRIVATE, str(vars(record)) + str(ack))
        self.assertFalse(self.t.links.items() or self.t.links.queue())

    def test_exact_versions_across_both_receivers(self):
        for version in ("2.0", "0.1", "1.1", "1.0.0", "1", None, ["2.0"], "02.0", "2.1\u0669"):
            reason = "unsupported_major_version" if version in ("2.0", "0.1") else "schema_invalid"
            with self.subTest(version=version):
                self.assert_rejected({**self.request, "contract_version": version}, reason)
                bad = {**self.peer.capability(), "contract_version": version}
                with patch.object(self.peer, "capability", return_value=bad), \
                        patch.object(self.peer, "read_facts") as read, self.assertRaises(EhrRefusal) as error:
                    self.read()
                self.assertEqual(str(error.exception), reason)
                read.assert_not_called()

    def test_invalid_request_cannot_emit_a_rejection_after_grant_loss(self):
        expired = replace(self.access, digest="0" * 64)
        with patch.object(self.chart, "access", side_effect=[self.access, expired]), \
                self.assertNoLogs(LOG), self.assertRaises(EhrRefusal):
            self.receive({**self.request, "extra": PRIVATE})
        self.assertFalse(self.t.links.items())

    def test_untrusted_uuid_shaped_input_does_not_name_an_ack_recipient(self):
        with self.assertNoLogs(LOG), self.assertRaises(EhrRefusal):
            self.receive({**self.request, "link_id": self.request["message_id"], "extra": PRIVATE})
        self.assertFalse(self.t.links.items())

    def test_malformed_marker_using_non_ascii_digits_is_not_a_supported_version_syntax(self):
        with self.assertRaises(EhrRefusal) as error:
            require_version("2.1\u0669")
        self.assertEqual(error.exception.code, "schema_invalid")

    def test_invalid_proposal_is_not_retained_and_only_ids_and_code_reach_diagnostics(self):
        for level in ("envelope", "payload", "proposed"):
            message = deepcopy(self.request)
            target = {"envelope": message, "payload": message["payload"],
                      "proposed": message["payload"]["proposed"]}[level]
            target["extra"] = PRIVATE
            self.assert_rejected(message)
        message = deepcopy(self.request)
        message["payload"]["fields"].append("legal_name")
        self.assert_rejected(message)
        self.assertEqual(self.receive(self.request)["payload"]["result"], "received")
        self.assertEqual(len(self.t.links.items()), 1)

    def test_untrusted_route_or_bad_correlation_cannot_elicit_a_reply_or_log(self):
        before = self.t.links.db.total_changes
        for field in ("link_id", "message_id", "request_id", "subject", "issuer", "contract", "message_type"):
            for invalid in (PRIVATE, {"field": PRIVATE}, None):
                msg = deepcopy(self.request)
                msg["extra"] = PRIVATE
                target = msg["payload"] if field == "request_id" else msg
                target[field] = invalid
                with self.subTest(field=field), self.assertNoLogs(LOG), self.assertRaises(EhrRefusal) as error:
                    self.receive(msg)
                self.assertNotIn(PRIVATE, str(error.exception))
        self.assertEqual(self.t.links.db.total_changes, before)

    def test_unadmitted_channel_or_changed_schema_cannot_create_work(self):
        before = self.t.links.db.total_changes
        for bad in ({"contract": "other"}, {"digest": None}, {"digest": "f" * 64},
                    {"subject": "other"}, {"role": "other"}, {"version": "1.1"}):
            with self.assertNoLogs(LOG), self.assertRaises(EhrRefusal):
                self.service.receive({**self.request, "extra": PRIVATE}, access=replace(self.access, **bad))
        with patch.object(self.service.links, "schema_path", FACTS), self.assertRaises(EhrRefusal):
            self.receive(self.request)
        with patch.object(self.peer, "capability") as capability, self.assertRaises(EhrRefusal):
            read_final_visit(self.peer, self.link, VISIT, LINK)
        capability.assert_not_called()
        self.assertEqual(self.t.links.db.total_changes, before)

    def test_unknown_reason_text_never_becomes_an_error_message(self):
        for code in (PRIVATE, [PRIVATE], None):
            error = EhrRefusal(code)
            self.assertEqual(error.code, "schema_invalid")
            self.assertNotIn(PRIVATE, str(error) + repr(error))

    def test_clinical_response_with_unexpected_content_is_discarded(self):
        original = self.peer.read_facts(VISIT, purpose="billing")
        for path in ((), ("payload",), ("payload", "conditions", 0)):
            bad = deepcopy(original)
            target = bad
            for key in path:
                target = target[key]
            target["unexpected"] = PRIVATE
            with self.assertNoLogs(LOG), patch.object(self.peer, "read_facts", return_value=bad), \
                    self.assertRaises(EhrRefusal) as error:
                self.read()
            self.assertEqual(str(error.exception), "schema_invalid")
            self.assertNotIn(PRIVATE, repr(vars(error.exception)))

    def test_clinical_and_patient_link_transport_errors_are_safe(self):
        for target, name, call in ((self.peer, "capability", self.read),
                                   (self.peer, "read_facts", self.read),
                                   (self.chart, "access", lambda: self.receive(self.request))):
            for kind in (TimeoutError, OSError):
                with self.subTest(name=name), patch.object(target, name, side_effect=kind(PRIVATE)), \
                        self.assertRaises(kind) as error:
                    call()
                self.assertNotIn(PRIVATE, str(error.exception) + repr(error.exception))
                self.assertIsNone(error.exception.__context__)
        self.assertFalse(self.t.links.items())

    def test_peer_decode_error_never_repeats_the_private_response(self):
        for error in (json.JSONDecodeError(PRIVATE, PRIVATE, 0), UnicodeError(PRIVATE)):
            with patch.object(self.peer, "read_facts", side_effect=error), self.assertRaises(EhrRefusal) as caught:
                self.read()
            self.assertEqual(str(caught.exception), "schema_invalid")
            self.assertIsNone(caught.exception.__context__)

    def test_shared_site_uses_contract_calls_without_accessing_the_other_database(self):
        # A co-located chart shares Frappe configuration. No Frappe database access is available.
        class NoPeerTables:
            def __getattr__(self, _):
                raise AssertionError("Unexpected database call")

        with patch.object(sys.modules["frappe"], "db", NoPeerTables()), \
                patch.object(self.peer, "read_facts", wraps=self.peer.read_facts) as read:
            self.assertEqual(self.read()["payload"]["result"], "facts")
            read.assert_called_once_with(VISIT, purpose="billing")
            self.assertEqual(self.receive(self.request)["payload"]["result"], "received")
            self.assertEqual(len(self.service.work(PATIENT)), 1)
