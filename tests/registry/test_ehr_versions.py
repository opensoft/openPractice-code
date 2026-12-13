"""EB-10 refusal reasons on the signed site endpoints, before payload processing."""

from importlib.util import find_spec, module_from_spec
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch
from uuid import uuid4

from open_practice.ehr_wire import Refused


class SiteVersionTests(TestCase):
    def setUp(self):
        self.link = str(uuid4())
        self.cfg = {
            "role": "practice", "tenant": "SYN", "chart": "chart", "practice": "practice",
            "local_site": "practice.localhost", "peer_site": "chart.localhost",
            "operators": {"synthetic-operator": "SYN-OPERATOR"}, "integration_user": "synthetic-peer", "transport_key": "ab" * 32,
            "links": {self.link: {"patient": "SYN-P", "subscriber": "SYN-S", "billing_access": "active"}},
        }
        self.session = SimpleNamespace(user="synthetic-peer")
        frappe = SimpleNamespace(
            conf={"ehr_exchange": self.cfg}, local=SimpleNamespace(site="practice.localhost"),
            session=self.session, whitelist=lambda **kwargs: lambda fn: fn,
        )
        self.enterContext(patch.dict("sys.modules", {
            "frappe": frappe, "frappe.utils.password": SimpleNamespace(decrypt=Mock(), encrypt=Mock()),
        }))
        self.links = self.controller("open_practice.ehr_links")
        self.facts = self.controller("open_practice.ehr_site")
        self.facts.locked = Mock()

    @staticmethod
    def controller(name):
        # Import each controller against this test site without caching the fake site.
        spec = find_spec(name)
        module = module_from_spec(spec)
        spec.loader.exec_module(module)
        module.decode_wire = Mock(side_effect=AssertionError("payload reached"))
        return module

    def refused(self, controller, version, reason):
        with self.subTest(contract=controller.__name__, version=version):
            with self.assertRaises(Refused) as exc:
                controller.receive(self.link, version, "unused")
            self.assertEqual(str(exc.exception), reason)
            controller.decode_wire.assert_not_called()

    def test_distinguish_major_minor_and_malformed_versions(self):
        self.refused(self.links, "2.0", "unsupported_major_version")
        self.refused(self.facts, "2.1", "schema_invalid")
        for controller in (self.links, self.facts):
            for marker in ("0.1", "3.0", "197.9"):
                self.refused(controller, marker, "unsupported_major_version")
            for marker in ("1.1", "1", "03.0", "3.01", "3.0\n", "٣.0", None, [], {}, False):
                self.refused(controller, marker, "schema_invalid")

        self.facts.locked.assert_not_called()

    def test_unbound_links_fail_before_accessing_the_ledger(self):
        for invalid in ([], {}, None, str(uuid4())):
            self.link = invalid
            for controller in (self.links, self.facts):
                for marker in ("1.0", "3.0"):
                    self.refused(controller, marker, "binding_required")
        self.facts.locked.assert_not_called()

    def test_supported_versions_continue_to_payload_authentication(self):
        for controller, version in ((self.links, "1.0"), (self.facts, "1.0"), (self.facts, "2.0")):
            with self.subTest(contract=controller.__name__, version=version):
                with self.assertRaisesRegex(AssertionError, "payload reached"):
                    controller.receive(self.link, version, "unused")
                controller.decode_wire.assert_called_once_with("unused")
                controller.decode_wire.reset_mock()
        self.assertEqual(self.facts.locked.call_count, 2)

    def test_unauthorized_sender_fails_before_version_classification(self):
        for user in ("Guest", "synthetic-operator", "synthetic-other"):
            self.session.user = user
            for controller in (self.links, self.facts):
                with self.subTest(user=user):
                    self.refused(controller, "3.0", "not_authorized")
        self.facts.locked.assert_not_called()
