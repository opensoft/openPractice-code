"""Portal entry uses the site's configured landing and a fresh sign-in after a hold."""

from dataclasses import replace
from importlib import import_module
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

import open_practice
from open_practice.patient_portal.identity import Keycloak
from open_practice.patient_portal.workflows import Held


def response(body, *, status=200, **kwargs):
    return SimpleNamespace(body=body, status=status, **kwargs)


class PortalEntryTests(TestCase):
    def setUp(self):
        self.site = Mock()
        modules = {
            "frappe": self.site,
            "werkzeug.wrappers": SimpleNamespace(Response=response),
            "jwt": SimpleNamespace(PyJWTError=ValueError),
            "requests": SimpleNamespace(RequestException=ConnectionError),
        }
        with patch.dict(vars(open_practice), frappe_keycloak=Mock()), patch.dict("sys.modules", modules):
            entry = import_module("open_practice.patient_portal.frappe_entry")
        self.login = Mock(callback="/api/method/practice.portal.callback")
        self.login.begin.return_value = "https://id.example.test/auth"
        self.user = Keycloak("https://id.example.test/realms/example", "portal")._verified_subject("approved")
        self.login.complete.return_value = self.user
        self.read_secret, self.prepare = Mock(), Mock()
        self.entry = entry.PortalEntry(self.login, "/api/method/practice.screen", self.read_secret, self.prepare)

    def private(self, result, status):
        self.assertEqual(result.status, status)
        self.assertEqual(result.headers["Cache-Control"], "no-store")
        self.assertEqual(result.headers["Referrer-Policy"], "no-referrer")

    def test_site_supplies_the_mount_and_the_only_landing(self):
        page = self.entry.entry()
        self.private(page, 200)
        self.assertIn('href="/api/method/practice.portal.begin"', page.body)
        self.assertIn("Sign in with Keycloak", page.body)
        self.assertIn("frame-ancestors 'none'", page.headers["Content-Security-Policy"])
        self.read_secret.assert_not_called()
        start = self.entry.begin()
        self.private(start, 303)
        self.assertEqual(start.headers["Location"], self.login.begin.return_value)
        self.login.complete.assert_not_called()
        self.prepare.assert_not_called()

    def test_return_prepares_only_the_verified_identity_and_commits_before_landing(self):
        events = []
        self.prepare.side_effect = lambda person: events.append(person)
        self.site.db.commit.side_effect = lambda: events.append("commit")
        result = self.entry.callback("state", "code", None)
        self.private(result, 303)
        self.assertEqual(result.headers["Location"], "/api/method/practice.screen")
        self.login.complete.assert_called_once_with("state", "code", None, read_secret=self.read_secret)
        self.assertEqual(events, [self.user, "commit"])
        self.assertEqual(result.body, "")

    def test_cancel_and_provider_failure_offer_a_clean_retry_without_a_view(self):
        for failure in [Held(), ConnectionError("provider details"), FileNotFoundError("private path")]:
            with self.subTest(kind=type(failure)):
                self.login.complete.side_effect = failure
                result = self.entry.callback("state", "private code", "user_cancelled")
                self.private(result, 403)
                self.assertIn("Sign-in unavailable", result.body)
                self.assertIn("Contact your practice", result.body)
                self.assertIn('href="/api/method/practice.portal.begin"', result.body)
                for detail in ("user_cancelled", "private code", "provider details", "private path"):
                    self.assertNotIn(detail, result.body)
                self.assertNotIn("Location", result.headers)
        self.prepare.assert_not_called()
        self.site.db.commit.assert_not_called()
        self.login.complete.side_effect = None
        self.private(self.entry.begin(), 303)
        self.private(self.entry.callback("fresh state", "fresh code", None), 303)
        self.prepare.assert_called_once_with(self.user)
        self.site.db.commit.assert_called_once_with()

    def test_held_view_rolls_back_and_never_redirects(self):
        self.prepare.side_effect = Held()
        result = self.entry.callback("state", "code", None)
        self.private(result, 403)
        self.assertNotIn("Location", result.headers)
        self.assertIn("Contact your practice", result.body)
        self.assertIn("Sign in with Keycloak", result.body)
        self.site.db.rollback.assert_called_once_with()
        self.site.db.commit.assert_not_called()

    def test_mount_and_landing_must_be_fixed_frappe_methods(self):
        for path in ["", "/api/method/practice.screen?patient=x", "https://other.test/", "//other.test"]:
            with self.subTest(path=path), self.assertRaises(ValueError):
                replace(self.entry, landing=path)
        with self.assertRaises(ValueError):
            replace(self.entry, login=Mock(callback="/api/method/practice.other"))

    def test_keycloak_exit_returns_to_the_configured_patient_entry(self):
        self.login.provider = Keycloak("https://id.example.test/realms/example", "patient-portal")
        self.login.origin = "https://practice.test"
        link = self.entry.logout_link
        self.assertEqual(link, '<a href="https://id.example.test/realms/example/protocol/openid-connect/logout?'
                         'client_id=patient-portal&amp;post_logout_redirect_uri=https%3A%2F%2Fpractice.test'
                         '%2Fapi%2Fmethod%2Fpractice.portal.entry">Finish signing out of Keycloak</a>')
        self.read_secret.assert_not_called()
