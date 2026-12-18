"""Synthetic admission tests. The installed pair separately exercises the site routes."""
import sys
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

from open_practice import ehr_handoff as handoff
from open_practice.handoff_wire import PIN, STATUS, validator


class DocumentationStatus(TestCase):
    def setUp(self):
        self.cfg = dict(tenant="tenant", practice="practice", chart="chart", documentation_status_pin=PIN,
                        links={"link": dict(patient="target", subscriber="payer-ref", billing_access="active",
                                            encounters=["visit"])})
        self.result = dict(tenant="tenant", practice="practice", chart="chart", patient="target", link="link",
                           encounter="visit", request="1" * 32, contract=STATUS, contract_version="1.0",
                           status="unsigned")

    def read(self, answer, *, revoked=False):
        db = SimpleNamespace(sql=lambda *_: [(1,)] if revoked else [])
        with patch.dict(sys.modules, frappe=SimpleNamespace(db=db)), patch.object(
            handoff, "config", return_value=self.cfg
        ), patch.object(handoff, "_request", return_value=("1" * 32, answer)):
            return handoff.unsigned("visit", "payer-ref")

    def test_bound_unsigned_only(self):
        self.assertTrue(self.read(self.result))
        for state in ("withdrawn", "unavailable", "final"):
            self.assertFalse(self.read(dict(self.result, status=state)))

    def test_no_clinical_content_or_mismatched_subject(self):
        extra = dict(self.result, diagnoses=[])
        self.assertFalse(validator().is_valid(extra))
        self.assertFalse(self.read(extra))
        for key in self.result:
            self.assertFalse(self.read(dict(self.result, **{key: "0" * 32})))

    def test_ends_and_unsupported_peers_are_neutral(self):
        self.assertFalse(self.read(self.result, revoked=True))
        self.cfg["links"]["link"]["billing_access"] = "paused"
        self.assertFalse(self.read(self.result))
        self.cfg["links"]["link"]["billing_access"] = "active"
        self.cfg.pop("documentation_status_pin")
        self.assertFalse(self.read(self.result))
