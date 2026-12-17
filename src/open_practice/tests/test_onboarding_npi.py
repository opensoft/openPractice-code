"""SL-11 server checks for the boundary between QA fixtures and CMS NPPES."""

import runpy
from pathlib import Path
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit

from open_practice import npi_registry


QA_SITES = ("practicelab.localhost", "practicelab.opensoft.dev")


class OnboardingNpiTest(TestCase):
    def setUp(self):
        self.frappe = Mock()
        self.frappe.local.site = QA_SITES[0]
        self.frappe.PermissionError = PermissionError
        self.enabled = Mock(return_value=True)
        self.frappe.get_roles.return_value = ["OpenPractice Practice Administrator"]
        self.frappe.whitelist.side_effect = lambda **_: lambda fn: fn
        self.frappe.throw.side_effect = ValueError
        modules = {
            "frappe": self.frappe,
            "frappe.utils": Mock(),
            "open_practice.frappe_session_desk": SimpleNamespace(enabled=self.enabled),
        }
        transport = patch.object(npi_registry, "urlopen")
        self.http = transport.start()
        self.addCleanup(transport.stop)
        source = Path(__file__).resolve().parents[1] / "frappe_practice_onboarding.py"
        with patch.dict("sys.modules", modules), patch.object(
            npi_registry, "lookup_facility", wraps=npi_registry.lookup_facility,
        ) as self.registry:
            self.lookup = runpy.run_path(str(source))["lookup_npi"]

    def test_registered_synthetic_identifier_uses_only_the_fixture(self):
        for site in QA_SITES:
            with self.subTest(site=site):
                self.frappe.local.site = site
                result = self.lookup("S1992677330")
                self.assertEqual(result["match"], "synthetic")
                self.assertEqual(result["fields"]["office_name"], "Synthetic Denver QA Office")
        self.registry.assert_not_called()
        self.http.assert_not_called()

    def test_unknown_synthetic_identifier_does_not_fall_back_to_cms(self):
        for site in QA_SITES:
            with self.subTest(site=site):
                self.frappe.local.site = site
                self.assertEqual(self.lookup("S1992677331"), {"match": "synthetic_not_found"})
        self.registry.assert_not_called()
        self.http.assert_not_called()

    def test_non_qa_site_rejects_synthetic_identifiers_before_lookup(self):
        self.frappe.local.site = "practice.example.invalid"
        for identifier in ("S1992677330", "S1992677331"):
            with self.subTest(identifier=identifier), self.assertRaises(ValueError):
                self.lookup(identifier)
        self.registry.assert_not_called()
        self.http.assert_not_called()

    def test_disabled_practice_and_non_admin_cannot_look_up_identifiers(self):
        for enabled, roles in (
            (False, ["OpenPractice Practice Administrator"]),
            (True, ["All", "OpenPractice Scheduler"]),
            (True, []),
        ):
            self.enabled.return_value = enabled
            self.frappe.get_roles.return_value = roles
            # Synthetic 90000000x provider fixtures. See tests/registry/fixture-provenance.md.
            for identifier in ("S1992677330", "S1992677331", "9000000049"):
                with self.subTest(enabled=enabled, roles=roles, identifier=identifier):
                    with self.assertRaises(PermissionError):
                        self.lookup(identifier)
        self.registry.assert_not_called()
        self.http.assert_not_called()

    def test_numeric_identifier_uses_the_registry_transport(self):
        self.http.return_value.__enter__.return_value.read.return_value = b'{"results":[]}'
        self.assertEqual(self.lookup("9000000049"), {"match": "not_found"})
        self.registry.assert_called_once_with("9000000049")
        self.http.assert_called_once()
        url = urlsplit(self.http.call_args.args[0].full_url)
        self.assertEqual(url.hostname, "npiregistry.cms.hhs.gov")
        self.assertEqual(parse_qs(url.query)["number"], ["9000000049"])
