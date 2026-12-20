"""Verify the synthetic realm and actual Keycloak sign-ins expected per installed journey."""

from collections import Counter
from importlib.util import module_from_spec, spec_from_file_location
import os
from pathlib import Path
from unittest import TestCase
from unittest.mock import Mock, patch


def load(name):
    spec = spec_from_file_location(name, Path(__file__).with_name(name + ".py"))
    module = module_from_spec(spec)
    with patch.dict("sys.modules", {"playwright.sync_api": Mock()}), patch.dict(os.environ, T026_KEYCLOAK="0"):
        spec.loader.exec_module(module)
    return module


class KeycloakJourneys(TestCase):
    @classmethod
    def setUpClass(cls):
        cls.realm = load("t026_realm")
        cls.browser = load("t026_browser")

    def verify(self, options, realm, callbacks, **result):
        users = {f"synthetic.{name}@registry.test" for name in self.realm.fixture_users(realm)}
        evidence = self.browser.keycloak_result(options, users, callbacks, result)
        self.assertEqual(evidence["logins"], dict(callbacks))
        self.assertTrue(evidence["native_callback"])
        self.assertFalse(evidence["password_path"])
        return evidence

    def test_household_requires_separate_verifier_and_both_adults(self):
        mode = ["--household"]
        roles = {"registrar", "portal", "household", "concurrent-registrar"}
        self.assertCountEqual(self.realm.fixture_users(mode), roles)
        evidence = self.verify(mode, mode, Counter(roles))
        self.assertNotIn("facility_without_assignment_denied", evidence)
        for role in roles:
            with self.subTest(role=role), self.assertRaises(AssertionError):
                self.verify(mode, mode, Counter(roles - {role}))
        with self.assertRaises(AssertionError):
            self.verify(mode, [], Counter(roles))

    def test_single_patient_requires_both_sign_ins_and_no_extra_callbacks(self):
        for option in ("--delivery-timeout", "--no-healthlinc", "--claim-rehearsal", "--cancellation"):
            with self.subTest(option=option):
                pair = Counter(registrar=1, portal=1)
                self.assertNotIn("facility_without_assignment_denied", self.verify([option], [], pair))
                for invalid in (Counter(registrar=1), pair + Counter(portal=1), pair + Counter(facility=1)):
                    with self.assertRaises(AssertionError):
                        self.verify([option], [], invalid)

    def test_guest_requires_only_registrar_and_no_patient_account(self):
        for option in ("--account-free", "--contact-window"):
            with self.subTest(option=option):
                counts = Counter(registrar=1)
                self.assertTrue(self.verify([option], ["--staff-only"], counts,
                                            counts={"account_free": True})["staff_only"])
                with self.assertRaises(AssertionError):
                    self.verify([option], [], counts, counts={"account_free": True})
                with self.assertRaises(AssertionError):
                    self.verify([option], ["--staff-only"], counts, counts={"account_free": False})

    def test_full_journey_retains_six_callbacks_and_facility_check(self):
        counts = Counter(registrar=1, portal=2, household=1, facility=1, **{"other-registrar": 1})
        for args in ([], ["--patient-first"], ["--installed-healthlinc"],
                     ["--installed-healthlinc", "--patient-first"]):
            with self.subTest(args=args):
                self.assertTrue(self.verify(args, [], counts)["facility_without_assignment_denied"])
                with self.assertRaises(AssertionError):
                    self.verify(args, [], counts - Counter(facility=1))

    def test_idle_requires_initial_and_fresh_sign_ins(self):
        for option in ("--idle", "--idle-default"):
            self.verify([option], [], Counter(registrar=2, portal=4))
            with self.assertRaises(AssertionError):
                self.verify([option], [], Counter(registrar=1, portal=3))

    def test_unknown_or_combined_modes_are_rejected(self):
        for options in (["--unexpected"], ["--household", "--staff-only"]):
            with self.assertRaises(ValueError):
                self.realm.fixture_users(options)
            with self.assertRaises(ValueError):
                self.verify(options, [], Counter(registrar=1, portal=1))
