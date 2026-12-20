"""Frappe portal screen contract, independent of the isolated registry adapter."""

from contextlib import nullcontext
from importlib import import_module
import os
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

from open_practice.patient_portal.views import Context
from open_practice.patient_portal.workflows import Held


class PortalScreenTests(TestCase):
    def setUp(self):
        self.origin = "https://practice.test"
        self.request = SimpleNamespace(
            host="practice.test", method="GET", is_secure=True, query_string=b"", cookies={},
        )
        self.site = Mock(request=self.request, conf={"open_practice_portal_screen": 1}, session=Mock(user="Guest"))
        self.site.DoesNotExistError = LookupError
        self.site.whitelist.side_effect = lambda **kwargs: lambda fn: fn
        self.host = Mock()
        self.owner = Mock()
        self.modules = {
            "frappe": self.site, "open_practice.portal_site": self.host,
            "werkzeug.wrappers": SimpleNamespace(Response=lambda body, **args: Mock(body=body, **args)),
            "cryptography.fernet": SimpleNamespace(InvalidToken=type("InvalidToken", (Exception,), {})),
        }

    def load(self, *, enabled=True):
        state = patch.dict("sys.modules", self.modules)
        state.start()
        self.addCleanup(state.stop)
        with patch.dict(os.environ, {"OPEN_PRACTICE_PORTAL_SCREEN": "1" if enabled else "0"}):
            return import_module("open_practice.patient_portal.web")

    def binding(self, web, role="guest"):
        self.command = Mock(return_value=nullcontext(self.owner))
        self.context = Context(role)
        self.save = Mock()
        self.host.screen_controller.return_value = web.PortalScreen(
            self.origin, self.command, Mock(return_value=self.context), Mock(return_value=("view", "guard")),
            self.save, Mock(return_value="Facility roster"),
        )

    def test_screen_is_absent_by_default(self):
        web = self.load(enabled=False)
        self.assertFalse(hasattr(web, "screen"))
        self.site.whitelist.assert_not_called()

    def test_guest_entry_and_forms_work_without_a_sign_in_client(self):
        web = self.load()
        self.binding(web)
        result = web.screen()
        self.assertEqual(result.status, 200)
        self.assertIn("No account is needed", result.body)
        self.assertEqual(result.body.count('action="/api/method/open_practice.patient_portal.web.screen"'), 2)
        self.assertNotIn("csrf_token", result.body)
        self.assertIn("no-store", result.headers["Cache-Control"])
        self.assertEqual(result.headers["X-Frame-Options"], "DENY")
        self.host.controller.assert_not_called()
        self.owner.record_response.assert_called_once_with(result.body)
        self.save.assert_called_once_with(self.context, "view", "guard")
        result.set_cookie.assert_called_once_with(web.COOKIE, "view", max_age=900, secure=True, httponly=True,
                                                  samesite="Strict", path="/")

    def test_each_request_requires_the_same_enabled_site_and_https_origin(self):
        web = self.load()
        self.binding(web)
        self.site.conf.clear()
        with self.assertRaises(LookupError):
            web.screen()
        self.site.conf["open_practice_portal_screen"] = 1
        self.request.is_secure = False
        with self.assertRaises(LookupError):
            web.screen()
        self.host.screen_controller.assert_not_called()
        self.request.is_secure = True
        self.request.host = "second.test"
        with self.assertRaises(LookupError):
            web.screen()
        self.command.assert_not_called()

    def test_facility_view_is_separate_from_the_patient_view(self):
        web = self.load()
        self.site.session.user = "representative"
        self.binding(web, "facility")
        result = web.screen()
        self.assertEqual(result.body, "Facility roster")
        self.save.assert_not_called()
        result.set_cookie.assert_not_called()
        self.host.screen_controller.return_value.scope.side_effect = Held()
        self.assertEqual(web.screen().status, 403)

    def test_interrupted_commit_does_not_publish_a_cookie_or_result(self):
        web = self.load()
        self.binding(web)
        self.save.side_effect = InterruptedError()
        result = web.screen()
        self.assertEqual(result.status, 503)
        self.assertNotIn("No account is needed", result.body)
        self.assertIn('href="' + web.PATH + '"', result.body)
        result.set_cookie.assert_not_called()

    def test_authenticated_form_keeps_csrf_and_posts_back_to_the_application_screen(self):
        web = self.load()
        form = web.FormScreen(self.owner, Context("staff"), "guard")
        form.csrf = "form-proof"
        body = form.form("Confirm", "confirm")
        self.assertIn('name="csrf_token" value="form-proof"', body)
        self.assertIn('action="' + web.PATH + '"', body)
