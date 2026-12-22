"""Staff-only EHR link routes use the installed adapter and existing journal."""

from contextlib import ExitStack
from importlib import import_module
import json
import sys
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

import open_practice
import open_practice.registry as registry
from open_practice.registry import ehr_link_site, ehr_staff
from open_practice.registry.ehr_link import DIGEST, LINK_CAPABILITY, LinkRoute


class OfficeLinkTest(TestCase):
    def setUp(self):
        stack = self.enterContext(ExitStack())
        site = self.site = Mock()
        site.PermissionError = PermissionError
        site.whitelist.side_effect = lambda **options: lambda handler: handler
        stack.enter_context(patch.dict(vars(open_practice)))
        stack.enter_context(patch.dict(vars(registry)))
        stack.enter_context(patch.dict(sys.modules, {"frappe": site, "frappe.utils": Mock()}))
        self.api = import_module("open_practice.registry.api.v1")
        stack.enter_context(patch.object(self.api, "frappe", site))
        self.session = stack.enter_context(patch.object(self.api, "require_staff_session"))
        self.auth = stack.enter_context(patch.object(self.api, "authorize_request"))
        self.grants = stack.enter_context(patch("open_practice.registry.frappe_context.authorize_request"))
        self.grants.return_value = SimpleNamespace(roster_id="staff", party_id="party")
        site.request.args = {}
        site.request.mimetype = "application/json"
        site.local.site = "practice.test"
        self.scope = {"practice_id": "practice", "office_id": "office"}
        self.patient = {**self.scope, "patient_id": "patient", "active": True}
        self.route = LinkRoute("practice", "office", "practice.test", "chart.test")
        self.name = "test_connector.patient_link"
        self.policy = dict(practice_issuer="practice.test", ehr_issuer="chart.test", adapter=self.name)
        site.conf = {
            "registry_ehr_journal_key": "01" * 32,
            "registry_ehr_links": {"practice": {"office": self.policy}},
            "ehr_exchange": dict(role="practice", practice="practice.test", chart="chart.test",
                                 local_site="practice.test", peer_site="chart.test", tenant="test",
                                 integration_user="integration", operators=[], patient_link_pin=DIGEST,
                                 link_key="02" * 32, transport_key="03" * 32),
        }
        site.get_site_config.side_effect = lambda: site.conf.copy()
        site.get_hooks.return_value = [self.name]
        self.factory = site.get_attr.return_value

    def request(self, operation="preview", **overrides):
        self.site.local.response = {}
        self.site.request.get_json.return_value = {"request": {**self.scope, **overrides}}
        return getattr(self.api, operation + "_ehr_link")()

    def test_six_links_reach_only_the_named_operation_without_outer_write_locks(self):
        for action in ("preview", "confirm", "reconcile", "compare_pending", "compare_recovered", "confirm_recovered"):
            with self.subTest(action=action), patch.object(ehr_staff, action, return_value={"status": "ok"}) as call:
                self.assertEqual(self.request(action, example="input")["status"], "ok")
                self.auth.assert_not_called()
                self.grants.assert_called_with(**self.scope, capability=LINK_CAPABILITY)
                self.assertEqual([c.kwargs["capability"] for c in self.grants.call_args_list[-2:]],
                                 ["patient.read", LINK_CAPABILITY])
                self.site.get_attr.assert_called_with(self.name)
                self.factory.assert_called_with(self.route)
                call.assert_called_once_with({"example": "input"}, route=self.route, peer=self.factory.return_value,
                                             key=bytes.fromhex("01" * 32))
        self.site.db.get_value.assert_not_called()

    def test_stale_worker_does_not_offer_or_dispatch_link(self):
        for field in ("registry_ehr_links", "registry_ehr_journal_key", "ehr_exchange"):
            fresh = self.site.conf.copy()
            del fresh[field]
            self.site.get_site_config.side_effect = lambda: fresh
            with self.subTest(field=field), patch.object(ehr_staff, "preview") as preview:
                self.assertEqual(ehr_link_site.actions(self.patient), [])
                self.assertEqual(self.request()["code"], "temporarily_unavailable")
                preview.assert_not_called()
        self.factory.assert_not_called()

    def test_native_office_and_explicit_creation_grant(self):
        from open_practice import ehr_handoff
        from open_practice.registry.ehr_link import PatientLinks
        from open_practice.registry.transport import ApiFault

        self.site.get_attr.return_value = ehr_handoff.peer
        cfg = self.site.conf["ehr_exchange"]
        cfg.update(handoff_enabled=True, handoff_office=["practice", "office"])
        with patch.object(ehr_handoff, "exchange") as exchange:
            for settings in ({"handoff_enabled": False}, {"handoff_office": ["practice", "other"]}):
                with patch.dict(cfg, settings):
                    self.assertFalse(ehr_link_site.available(self.patient))
                    self.assertEqual(self.request()["code"], "temporarily_unavailable")
            peer = ehr_handoff.peer(self.route)
            service = SimpleNamespace(peer=peer)
            selection = dict(patient_id="patient", mode="create_new")
            for grant in ({}, {"active": True}, {"active": True, "create": 1}, {"active": False, "create": True}):
                cfg["handoff_subjects"] = {"patient": grant}
                self.assertEqual(ehr_link_site.actions(self.patient), ["ehr_link"])
                with self.assertRaises(ApiFault) as held:
                    PatientLinks._chart(service, selection)
                self.assertEqual((held.exception.status, held.exception.code), (409, "action_held"))
            cfg["handoff_subjects"]["patient"] = dict(active=True, create=True)
            self.assertEqual(ehr_link_site.actions(self.patient), ["ehr_link", "ehr_create"])
            self.assertIsNone(PatientLinks._chart(service, selection))
            exchange.assert_not_called()

    def test_no_write_proof_requires_exact_boolean_and_references(self):
        from open_practice import ehr_handoff
        from open_practice.ehr_contract import EhrRefusal

        self.site.conf["ehr_exchange"].update(handoff_enabled=True, handoff_office=["practice", "office"])
        peer = ehr_handoff.peer(self.route)
        sent = dict(subject={"openpractice_patient": {"value": "patient"}}, link_id="link", message_id="message")
        proof = dict(link="link", message="message", no_write=True)
        for operation in (lambda: peer.exchange(sent, if_match="1"),
                          lambda: peer.read_result("patient", "link", "message")):
            with patch.object(peer, "_send") as send:
                for change in ({"no_write": 1}, {"no_write": 1.0}, {"no_write": "true"}, {"no_write": False},
                               {"link": "different"}, {"message": "different"}, {"extra": True}):
                    send.return_value = dict(proof, **change)
                    with self.assertRaises(EhrRefusal):
                        operation()
                send.return_value = proof
                with self.assertRaises(ehr_handoff.RevisionRejected):
                    operation()

    def test_office_and_admission_must_both_match(self):
        self.assertTrue(ehr_link_site.available(self.patient))
        self.assertFalse(ehr_link_site.available({**self.patient, "active": False}))
        self.assertFalse(ehr_link_site.available({**self.patient, "practice_id": "other"}))
        self.assertFalse(ehr_link_site.available({**self.patient, "office_id": "other"}))
        self.assertEqual(self.request(office_id="other")["code"], "temporarily_unavailable")
        self.policy["ehr_issuer"] = "wrong.test"
        self.assertFalse(ehr_link_site.available(self.patient))
        self.policy["ehr_issuer"] = "chart.test"
        self.site.get_hooks.return_value = []
        self.assertFalse(ehr_link_site.available(self.patient))
        self.assertEqual(self.request()["code"], "temporarily_unavailable")
        self.site.conf.clear()
        self.assertFalse(ehr_link_site.available(self.patient))
        self.assertEqual(self.request()["code"], "temporarily_unavailable")
        self.factory.assert_not_called()

    def test_other_office_skips_grant_and_hook_lookup(self):
        self.assertFalse(ehr_link_site.available({**self.patient, "office_id": "other"}))
        self.grants.assert_not_called()
        self.site.get_hooks.assert_not_called()

    def test_invalid_journal_or_factory_never_offers_a_link(self):
        cfg = self.site.conf["ehr_exchange"]
        for key, bad in (("patient_link_pin", None), ("patient_link_pin", "wrong"),
                         ("link_key", "01" * 32), ("transport_key", "01" * 32)):
            with self.subTest(key=key), patch.dict(cfg, {key: bad}):
                self.assertFalse(ehr_link_site.available(self.patient))
                self.assertEqual(self.request()["code"], "temporarily_unavailable")
        self.factory.assert_not_called()
        self.site.get_attr.return_value = "invalid"
        self.assertFalse(ehr_link_site.available(self.patient))
        self.assertEqual(self.request()["code"], "temporarily_unavailable")

    def test_session_and_grant_failures_never_resolve_an_adapter(self):
        self.session.side_effect = PermissionError
        self.assertEqual(self.request()["code"], "permission_denied")
        self.session.side_effect = None
        self.grants.side_effect = PermissionError
        self.assertFalse(ehr_link_site.available(self.patient))
        self.assertEqual(self.request()["code"], "permission_denied")
        self.grants.side_effect = [self.grants.return_value, SimpleNamespace(roster_id="different", party_id="party")]
        self.assertEqual(self.request()["code"], "permission_denied")
        self.site.get_attr.assert_not_called()

    def test_no_browser_adapter_or_result_and_no_exception_text(self):
        self.site.request.args = {"office_id": "other"}
        self.assertEqual(self.request()["code"], "invalid_request")
        self.site.request.args = {}
        self.assertEqual(self.request(office_id=None)["code"], "invalid_request")
        # Use the actual reconciliation validator, without opening a database.
        with patch.object(ehr_staff, "_run", side_effect=lambda fn, body, **kw: fn(Mock(), body)):
            self.assertEqual(self.request("reconcile", patient_id="patient", adapter="supplied",
                                          result="linked")["code"], "invalid_request")
            self.site.get_attr.assert_called_with(self.name)
            self.factory.return_value.read_result.assert_not_called()
        with patch.object(ehr_staff, "confirm", side_effect=TimeoutError("synthetic-peer-detail")):
            result = self.request("confirm", comparison="synthetic-ticket", confirmed=True)
            self.assertEqual(result["code"], "outcome_indeterminate")
            self.assertNotIn("synthetic", json.dumps(result))
