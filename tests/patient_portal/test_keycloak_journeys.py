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
        actual = Counter(roles) + Counter(portal=1, household=1)
        exits = dict(local_exits=2, keycloak_exits=2, fresh_records=2)
        evidence = self.verify(mode, mode, actual, shared_browser=exits)
        with self.assertRaises(AssertionError):
            self.verify(mode, mode, Counter(roles), shared_browser=exits)
        with self.assertRaises(AssertionError):
            self.verify(mode, mode, actual, shared_browser=dict(exits, keycloak_exits=1))
        self.assertNotIn("facility_without_assignment_denied", evidence)
        for role in roles:
            with self.subTest(role=role), self.assertRaises(AssertionError):
                self.verify(mode, mode, actual - Counter({role: 1}), shared_browser=exits)
        with self.assertRaises(AssertionError):
            self.verify(mode, [], actual, shared_browser=exits)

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
        for args in ([], ["--patient-first"]):
            with self.subTest(args=args):
                self.assertTrue(self.verify(args, [], counts)["facility_without_assignment_denied"])
                with self.assertRaises(AssertionError):
                    self.verify(args, [], counts - Counter(facility=1))

    def test_installed_companion_requires_fresh_login_and_same_booking(self):
        counts = Counter(registrar=1, portal=3, household=1, facility=1, **{"other-registrar": 1})
        for extra, method in (([], "keyboard"), (["--patient-first"], "touch")):
            args = ["--installed-healthlinc", *extra]
            report = dict(local_exit=True, guest_reopened=True, keycloak_exit=True,
                          same_appointment=True, input=method)
            with self.subTest(method=method):
                check = self.verify(args, [], counts, visit_help={"return_after_exit": report})
                self.assertTrue(check["facility_without_assignment_denied"])
                for role in counts:
                    with self.assertRaises(AssertionError):
                        self.verify(args, [], counts - Counter({role: 1}), visit_help={"return_after_exit": report})
                for name in report:
                    with self.assertRaises(AssertionError):
                        incomplete = {**report, name: False}
                        self.verify(args, [], counts, visit_help={"return_after_exit": incomplete})

    def test_idle_requires_initial_and_fresh_sign_ins(self):
        for option in ("--idle", "--idle-default"):
            with self.subTest(option=option):
                self.assertEqual(self.browser.native_member_count([option]), 2)
            self.verify([option], [], Counter(registrar=2, portal=4))
            with self.assertRaises(AssertionError):
                self.verify([option], [], Counter(registrar=1, portal=3))

    def test_unknown_or_combined_modes_are_rejected(self):
        for options in (["--unexpected"], ["--household", "--staff-only"]):
            with self.assertRaises(ValueError):
                self.realm.fixture_users(options)
            with self.assertRaises(ValueError):
                self.verify(options, [], Counter(registrar=1, portal=1))

    def test_one_or_two_local_clients_each_have_one_fixed_return(self):
        for split in (False, True):
            clients = self.realm.make_clients(split=split)
            self.assertEqual(len(clients), 2 if split else 1)
            self.assertEqual(len({c["secret"] for c in clients}), len(clients))
            self.assertEqual(len({c["clientId"] for c in clients}), len(clients))
            for client in clients:
                self.assertFalse(client["directAccessGrantsEnabled"] or client["publicClient"])
                self.assertEqual(client["attributes"]["pkce.code.challenge.method"], "S256")
                self.assertEqual(len(client["redirectUris"]), 1)
            for name in ("registrar", "concurrent-registrar", "other-registrar", "portal", "household", "facility"):
                target, application = self.browser.login_target(f"synthetic.{name}@registry.test", split)
                expected = clients[int(split and name.endswith("registrar"))]
                self.assertEqual(application, expected["clientId"])
                self.assertEqual([target + "callback"], expected["redirectUris"])

    def test_each_role_checks_the_application_and_exact_callback(self):
        from urllib.parse import urlencode

        staff = "synthetic.registrar@registry.test"
        patient = "synthetic.portal@registry.test"
        for who, other in ((staff, patient), (patient, staff)):
            entry, client = self.browser.login_target(who, True)
            different, second = self.browser.login_target(other, True)
            for route, app in ((entry, client), (different, client), (entry, second)):
                url = "https://example.test/?" + urlencode({
                    "client_id": app, "redirect_uri": route + "callback", "code_challenge_method": "S256",
                })
                if (route, app) == (entry, client):
                    self.assertEqual(self.browser.check_destination(url, who, True), (entry, client))
                else:
                    with self.assertRaises(AssertionError):
                        self.browser.check_destination(url, who, True)

    def test_existing_members_required_per_native_journey(self):
        for args in (["--household"], ["--installed-healthlinc"], ["--installed-healthlinc", "--patient-first"]):
            with self.subTest(args=args):
                self.assertEqual(self.browser.native_member_count(args), 2)
        for arg in ("--delivery-timeout", "--no-healthlinc", "--account-free", "--contact-window",
                    "--claim-rehearsal", "--cancellation"):
            with self.subTest(arg=arg):
                self.assertEqual(self.browser.native_member_count([arg]), 1)

    def test_unrecognized_native_journey_cannot_use_default_counts(self):
        for args in ([], ["--patient-first"], ["--installed-healthlinc", "--household"],
                     ["--no-healthlinc", "--patient-first"], ["--idle", "--idle-default"], ["--unknown"]):
            with self.subTest(args=args), self.assertRaises(ValueError):
                self.browser.native_member_count(args)

    def test_installed_fallback_and_staff_login_share_one_browser_resolver_rule(self):
        prefix = "--host-resolver-rules="
        health = "MAP healthlinc.example.test 127.0.0.1:9443"
        staff = "MAP keycloak.test 127.0.0.1"
        for installed, native, rules in ((True, True, [health, staff]), (True, False, [health]),
                                         (False, True, [staff]), (False, False, [])):
            with self.subTest(installed=installed, native=native):
                self.assertEqual(self.browser.resolver_rules(installed, native),
                                 [prefix + ",".join(rules)] if rules else [])

    def test_native_registrars_share_staff_return_and_patients_use_portal_return(self):
        with patch.object(self.browser, "NATIVE_REGISTRARS", True):
            for name in ("registrar", "concurrent-registrar", "other-registrar", "practice-admin"):
                self.assertEqual(self.browser.login_target(f"synthetic.{name}@registry.test", True),
                                 (self.browser.ORIGIN + "/api/method/open_practice.frappe_keycloak.",
                                  "openpractice-t026-staff"))
            for name in ("portal", "household", "facility"):
                self.assertEqual(self.browser.login_target(f"synthetic.{name}@registry.test", True),
                                 (self.browser.LOGIN, "openpractice-t026"))
