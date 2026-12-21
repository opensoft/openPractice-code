"""The installed app supplies the fixed routes. Sites own identity and view selection."""

import os
from pathlib import Path
import runpy
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

import open_practice


class PortalRoutes(TestCase):
    def setUp(self):
        self.routes = {}

        def register(**options):
            def decorate(fn):
                self.routes[fn.__name__] = options
                return fn
            return decorate

        self.site = SimpleNamespace(
            get_installed_apps=Mock(return_value=["frappe", "open_practice"]),
            conf={"open_practice_portal_sign_in": 1}, whitelist=register,
            request=SimpleNamespace(is_secure=True, host="practice.test:8443"),
            DoesNotExistError=LookupError,
        )
        self.host = Mock()
        self.controller = self.host.controller.return_value
        self.controller.login.origin = "https://practice.test:8443"
        self.controller.login.callback = "/api/method/open_practice.patient_portal.sign_in.callback"
        modules = patch.dict("sys.modules", {"frappe": self.site, "open_practice.portal_site": self.host})
        modules.start()
        self.addCleanup(modules.stop)

    def load(self, enabled=True):
        with patch.dict(os.environ, {"OPEN_PRACTICE_PORTAL_SIGN_IN": "1" if enabled else "0"}):
            return runpy.run_path(str(Path(open_practice.__file__).parent / "patient_portal" / "sign_in.py"))

    def test_default_worker_registers_no_routes(self):
        module = self.load(enabled=False)
        self.assertFalse(self.routes)
        self.assertFalse({"entry", "begin", "callback"} & module.keys())
        self.host.controller.assert_not_called()

    def test_fixed_get_routes_only_forward_the_expected_callback_fields(self):
        module = self.load()
        self.assertEqual(self.routes, {name: {"allow_guest": True, "methods": ["GET"]}
                                       for name in ("entry", "begin", "callback")})
        self.assertIs(module["entry"](), self.controller.entry.return_value)
        self.assertIs(module["begin"](), self.controller.begin.return_value)
        result = module["callback"](state="state", code="code", next="/other", role="staff")
        self.assertIs(result, self.controller.callback.return_value)
        self.controller.callback.assert_called_once_with("state", "code", None)
        self.assertEqual(self.host.controller.call_count, 3)

    def test_same_worker_rechecks_the_site_on_each_request(self):
        module = self.load()
        module["entry"]()
        self.site.conf.clear()
        for name in self.routes:
            with self.assertRaises(LookupError):
                module[name]()
        self.site.conf["open_practice_portal_sign_in"] = 1
        self.site.request.is_secure = False
        with self.assertRaises(LookupError):
            module["begin"]()
        self.host.controller.assert_called_once_with()

    def test_missing_site_binding_has_no_fallback(self):
        module = self.load()
        with patch.dict("sys.modules", {"open_practice.portal_site": None}):
            with self.assertRaises(LookupError):
                module["callback"]()
        self.host.controller.assert_not_called()

    def test_configured_origin_and_return_must_match_the_installed_portal(self):
        module = self.load()
        self.site.request.host = "other.test"
        with self.assertRaises(LookupError):
            module["callback"]()
        self.site.request.host = "practice.test:8443"
        self.controller.login.callback = "/api/method/open_practice.frappe_keycloak.callback"
        with self.assertRaises(LookupError):
            module["callback"]()
        self.controller.callback.assert_not_called()

    def test_worker_selects_only_the_current_sites_installed_host(self):
        routes = self.load()
        other = Mock()
        other.controller.return_value.login = self.controller.login
        self.site.get_installed_apps.return_value.append("practice_host")
        with patch.dict("sys.modules", {"practice_host.portal_site": other}):
            self.site.conf["open_practice_portal_host_app"] = "practice_host"
            self.assertIs(routes["entry"](), other.controller.return_value.entry.return_value)
            self.site.get_installed_apps.assert_called_once_with(_ensure_on_bench=True)
            self.site.get_installed_apps.return_value.remove("practice_host")
            with self.assertRaises(LookupError):
                routes["entry"]()
            self.host.controller.assert_not_called()
            del self.site.conf["open_practice_portal_host_app"]
            self.assertIs(routes["entry"](), self.controller.entry.return_value)
        other.controller.assert_called_once_with()
        self.host.controller.assert_called_once_with()

    def test_unavailable_or_malformed_host_never_uses_the_bundled_controller(self):
        routes = self.load()
        self.site.get_installed_apps.return_value.append("practice_host")
        with patch.dict("sys.modules", {"practice_host.portal_site": None}):
            for name in ("practice_host", "absent", "a.b", " ", None, 1, ["practice_host"]):
                with self.subTest(name=name), self.assertRaises(LookupError):
                    self.site.conf["open_practice_portal_host_app"] = name
                    routes["entry"]()
        self.host.controller.assert_not_called()

    def test_a_broken_dependency_is_reported_to_frappe(self):
        routes = self.load()
        error = ModuleNotFoundError(name="site_dependency")
        with patch("open_practice.patient_portal.frappe_site.import_module", side_effect=error):
            with self.assertRaises(ModuleNotFoundError) as caught:
                routes["begin"]()
        self.assertIs(caught.exception, error)
