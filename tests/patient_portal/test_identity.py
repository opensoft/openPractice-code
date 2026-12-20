"""Verify client selection at the shared Keycloak code exchange boundary."""

from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

from open_practice.patient_portal.identity import Keycloak


class PortalExchange(TestCase):
    def setUp(self):
        self.provider = Keycloak("https://identity.example.test/realms/example", "portal")
        self.config = ("https://practice.example.test", self.provider.issuer, self.provider.client, "fixture")
        self.verifier = Mock(return_value={"sub": "synthetic-patient"})
        module = SimpleNamespace(CALLBACK="/staff", _claims=self.verifier)
        mounted = patch.dict("sys.modules", {"open_practice.frappe_keycloak": module})
        mounted.start()
        self.addCleanup(mounted.stop)

    def test_return_paths_keep_one_identity(self):
        staff = self.provider.exchange(self.config, {}, "first")
        self.verifier.assert_called_once_with(self.config, {}, "first", callback="/staff")
        patient = self.provider.exchange(self.config, {}, "second", callback="/portal")
        self.verifier.assert_called_with(self.config, {}, "second", callback="/portal")
        self.assertEqual(staff, patient)
        self.assertNotIn("synthetic-patient", repr(patient))

    def test_no_exchange_for_a_different_issuer_or_client(self):
        for field in (1, 2):
            config = list(self.config)
            config[field] = "other"
            with self.assertRaises(PermissionError):
                self.provider.exchange(tuple(config), {}, "unused")
        self.verifier.assert_not_called()

    def test_verifier_failure_or_missing_subject_never_returns_a_person(self):
        self.verifier.side_effect = ValueError("Sign-in unavailable")
        with self.assertRaises(ValueError):
            self.provider.exchange(self.config, {}, "expired")
        self.verifier.side_effect = None
        self.verifier.return_value = {"sub": ""}
        with self.assertRaises(PermissionError):
            self.provider.exchange(self.config, {}, "no-subject")
