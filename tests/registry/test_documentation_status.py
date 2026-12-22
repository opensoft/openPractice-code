"""Synthetic admission tests. The installed pair separately exercises the site routes."""
from unittest import TestCase
from unittest.mock import patch

from open_practice import ehr_handoff as handoff
from open_practice.handoff_wire import PIN, STATUS, validator


class DocumentationStatus(TestCase):
    def setUp(self):
        self.cfg = dict(tenant="tenant", practice="practice", chart="chart", documentation_status_pin=PIN,
                        handoff_enabled=True, handoff_office=["clinic", "office"],
                        links={"link": dict(patient="target", subscriber="payer-ref", billing_access="active",
                                            encounters=["visit"])})
        self.result = dict(tenant="tenant", practice="practice", chart="chart", patient="target", link="link",
                           encounter="visit", request="1" * 32, contract=STATUS, contract_version="1.0",
                           status="unsigned")

    def read(self, answer):
        with patch.object(handoff, "config", return_value=self.cfg), patch.object(
                handoff, "_request", return_value=("1" * 32, answer)):
            return handoff.StatusPreview("clinic", "office").read("link", "visit", "payer-ref")

    def test_bound_unsigned_only(self):
        self.assertEqual(self.read(self.result), "unsigned")
        for state in ("withdrawn", "unavailable", "final"):
            self.assertEqual(self.read(dict(self.result, status=state)), state)

    def test_no_clinical_content_or_mismatched_subject(self):
        extra = dict(self.result, diagnoses=[])
        self.assertFalse(validator().is_valid(extra))
        self.assertFalse(self.read(extra))
        for key in self.result:
            self.assertFalse(self.read(dict(self.result, **{key: "0" * 32})))

    def test_ends_and_unsupported_peers_are_neutral(self):
        self.cfg["links"]["link"]["billing_access"] = "paused"
        self.assertFalse(self.read(self.result))
        self.cfg["links"]["link"]["billing_access"] = "active"
        self.cfg.pop("documentation_status_pin")
        self.assertFalse(self.read(self.result))

    def test_status_deadline_is_shared_across_slow_successes_and_resets_per_listing(self):
        time = [100.0]
        with patch.object(handoff, "monotonic", side_effect=lambda: time[0]), patch.object(
                handoff, "config", return_value=self.cfg), patch.object(
                handoff, "_request", return_value=("1" * 32, self.result)) as request:
            preview = handoff.StatusPreview("clinic", "office")
            self.assertTrue(preview.read("link", "visit", "payer-ref"))
            time[0] += 2.5
            self.assertTrue(preview.read("link", "visit", "payer-ref"))
            self.assertLessEqual(sum(request.call_args.kwargs["timeout"]), 0.5)
            time[0] += 0.5
            self.assertFalse(preview.read("link", "visit", "payer-ref"))
            self.assertEqual(request.call_count, 2)
            self.assertTrue(handoff.StatusPreview("clinic", "office").read("link", "visit", "payer-ref"))

    def test_wrong_action_does_not_consume_the_remaining_schedule_budget(self):
        preview = handoff.StatusPreview("clinic", "office")
        with patch.object(handoff, "config", return_value=self.cfg), patch.object(
                handoff, "uuid4") as nonce, patch.object(handoff, "pack", return_value=b"synthetic"), patch.object(
                handoff, "exchange", return_value=b"response"), patch.object(handoff, "unpack", side_effect=[
                    {"action": "lookup", "body": {}}, {"action": "status", "body": self.result}]):
            nonce.return_value.hex = self.result["request"]
            self.assertIsNone(preview.read("link", "visit", "payer-ref"))
            self.assertEqual(preview.read("link", "visit", "payer-ref"), "unsigned")

    def test_short_wait_only_changes_the_preview_request(self):
        reply = {"action": "status", "body": {}}
        with patch.object(handoff, "pack", return_value=b"synthetic"), patch.object(
                handoff, "exchange", return_value=b"response") as transport, patch.object(
                handoff, "unpack", return_value=reply):
            handoff._request({}, "status", {}, timeout=(0.25, 0.5))
            self.assertEqual(transport.call_args.kwargs, {"handoff": True, "timeout": (0.25, 0.5)})
            reply["action"] = "lookup"
            handoff._request({}, "lookup", {})
            self.assertEqual(transport.call_args.kwargs, {"handoff": True})
