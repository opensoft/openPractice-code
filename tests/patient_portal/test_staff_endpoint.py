"""The two Flutter invitation controls share the installed staff registry endpoint."""

from importlib import import_module
import os
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch


class StaffInvitationEndpoint(TestCase):
    def setUp(self):
        self.origin = "https://practice.test"
        request = SimpleNamespace(host="practice.test", is_secure=True, method="POST",
                                  headers={"Origin": self.origin})
        self.frappe = Mock(conf={"open_practice_portal_invitations": 1}, request=request)
        self.frappe.whitelist.side_effect = lambda **options: lambda f: f
        self.frappe.DoesNotExistError = LookupError
        self.frappe.get_installed_apps.return_value = ["frappe", "open_practice"]
        self.frappe.PermissionError = PermissionError
        self.v1 = Mock()
        self.host = Mock()
        self.handler = self.host.invitation_controller.return_value
        self.handler.origin = self.origin
        modules = patch.dict("sys.modules", {
            "frappe": self.frappe,
            "open_practice.registry.api": SimpleNamespace(v1=self.v1),
            "open_practice.registry.frappe_context": Mock(),
            "open_practice.portal_site": self.host,
        })
        modules.start()
        self.addCleanup(modules.stop)

    def load(self, enabled=True):
        with patch.dict(os.environ, {"OPEN_PRACTICE_PORTAL_INVITATIONS": "1" if enabled else "0"}):
            return import_module("open_practice.patient_portal.staff")

    def test_default_worker_does_not_register_an_invitation_method(self):
        module = self.load(enabled=False)
        self.frappe.whitelist.assert_not_called()
        self.assertFalse(hasattr(module, "invitation_v1"))

    def test_site_flag_and_https_are_checked_before_loading_the_binding(self):
        module = self.load()
        self.frappe.conf.clear()
        with self.assertRaises(LookupError):
            module.invitation_v1()
        self.frappe.conf["open_practice_portal_invitations"] = 1
        self.frappe.request.is_secure = False
        with self.assertRaises(LookupError):
            module.invitation_v1()
        self.host.invitation_controller.assert_not_called()
        self.v1._response.assert_not_called()

    def test_authenticated_post_uses_office_scoped_registry_transport(self):
        module = self.load()
        self.frappe.whitelist.assert_called_once_with(methods=["POST"])
        result = module.invitation_v1(request={"practice_id": "A"})
        self.assertIs(result, self.v1._response.return_value)
        self.v1._response.assert_called_once_with(self.handler.handle, "patient.read", office_required=True)
        self.handler.handle.assert_not_called()

    def test_origin_and_request_host_must_match_the_current_site(self):
        module = self.load()
        self.frappe.request.headers = {}
        with self.assertRaises(PermissionError):
            module.invitation_v1()
        self.frappe.request.headers = {"Origin": self.origin}
        self.frappe.request.host = "other.test"
        with self.assertRaises(PermissionError):
            module.invitation_v1()
        self.v1._response.assert_not_called()

    def test_each_post_resolves_the_current_office_controller(self):
        module = self.load()
        module.invitation_v1()
        second = Mock(origin=self.origin)
        self.host.invitation_controller.return_value = second
        module.invitation_v1()
        self.assertEqual(self.host.invitation_controller.call_count, 2)
        self.v1._response.assert_called_with(second.handle, "patient.read", office_required=True)
