"""Native practice-admin and portal sign-in can share one disposable HTTPS site."""

from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
import runpy
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

import open_practice


class NativeStaffSite(TestCase):
    def setUp(self):
        self.site = Mock(conf={})
        self.enabled = Mock(return_value=True)
        stubs = {
            "frappe": self.site,
            "frappe.utils": Mock(),
            "frappe.rate_limiter": Mock(),
            "open_practice.frappe_practice_onboarding": Mock(),
            "open_practice.frappe_session_desk": SimpleNamespace(enabled=self.enabled),
        }
        with patch.dict("sys.modules", stubs):
            self.origin = runpy.run_path(str(Path(open_practice.__file__).with_name("frappe_account_signup.py")))[
                "qa_site_origin"
            ]
        spec = spec_from_file_location("realm", Path(__file__).with_name("t026_realm.py"))
        self.realm = module_from_spec(spec)
        spec.loader.exec_module(self.realm)

    def test_loopback_supports_both_benches_and_the_existing_qa_origin(self):
        for host in ("https://127.0.0.1:8443", "http://127.0.0.1:8000", "https://openpractice.opensoft.dev"):
            with self.subTest(host=host):
                self.site.conf["host_name"] = host
                self.assertEqual(self.origin(), host)
                self.enabled.return_value = False
                self.assertIsNone(self.origin())
                self.enabled.return_value = True

    def test_external_origins_and_non_origin_urls_stay_out_of_scope(self):
        for host in ("https://example.test", "https://localhost:8443", "https://127.0.0.1",
                     "https://127.0.0.1:8443/start", "https://127.0.0.1:8443?x", "https://127.0.0.1:8443#x"):
            with self.subTest(host=host):
                self.site.conf["host_name"] = host
                self.assertIsNone(self.origin())

    def test_guest_only_site_registers_only_the_native_registrar(self):
        clients = self.realm.make_clients(split=True, native_staff=True, staff_only=True)
        self.assertEqual([c["clientId"] for c in clients], ["openpractice-t026-staff"])
        self.assertEqual(clients[0]["redirectUris"],
                         ["https://127.0.0.1:8443/api/method/open_practice.frappe_keycloak.callback"])
        with self.assertRaises(ValueError):
            self.realm.make_clients(split=True, staff_only=True)

    def test_native_staff_and_portal_use_distinct_clients_and_fixed_returns(self):
        portal, staff = self.realm.make_clients(split=True, native_staff=True)
        prefix = "https://127.0.0.1:8443/api/method/open_practice."
        self.assertEqual(portal["redirectUris"], [prefix + "patient_portal.sign_in.callback"])
        self.assertEqual(staff["redirectUris"], [prefix + "frappe_keycloak.callback"])
        self.assertNotEqual(staff["clientId"], portal["clientId"])
        self.assertEqual(self.realm.fixture_users(["--native-staff"]), ("practice-admin", "portal", "facility"))
        with self.assertRaises(ValueError):
            self.realm.make_clients(split=False, native_staff=True)
