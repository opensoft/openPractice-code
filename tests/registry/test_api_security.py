"""Closed request and scoped opaque token contract tests."""

import unittest

from unittest.mock import patch

import bench_acceptance as bench
from bench_acceptance import require_tls_origin

from open_practice.registry.transport import ApiFault, closed_fields, request_payload
from open_practice.registry.tokens import RegistryTokens


class RequestContractTests(unittest.TestCase):
    def test_idle_probe_waits_for_both_clocks_and_fails_if_one_stalls(self):
        with patch.object(bench, "sleep") as wait, patch.object(bench, "monotonic", side_effect=[61, 64.5]):
            readings = iter([57.5, 61])
            bench.wait_for_idle_window(0, 0, 61, lambda: next(readings))
            wait.assert_called_once_with(3.5)
        with patch.object(bench, "monotonic", return_value=95), self.assertRaises(AssertionError):
            bench.wait_for_idle_window(0, 0, 61, lambda: 15)
        with patch.object(bench, "sleep") as wait, patch.object(bench, "monotonic", side_effect=[59, 61]):
            bench.wait_for_idle_window(0, 0, 61, lambda: 63)
            wait.assert_called_once_with(2)

    def test_registry_bench_uses_an_uncredentialed_loopback_https_origin(self):
        self.assertEqual(require_tls_origin("https://127.0.0.1:8443").port, 8443)
        self.assertEqual(require_tls_origin("https://[::1]:8443/").hostname, "::1")
        for origin in ("http://127.0.0.1:8000", "https://qa.example.test", "https://user@localhost",
                       "https://localhost/start", "https://localhost?extra=1", "https://localhost#fragment"):
            with self.subTest(origin=origin), self.assertRaises(ValueError):
                require_tls_origin(origin)

    def test_accepts_one_json_request_object(self):
        payload = {"practice_id": "synthetic-practice"}
        self.assertIs(request_payload({"request": payload}, "application/json"), payload)

    def test_does_not_accept_extra_top_level_fields_or_query_form(self):
        for body, mime in (
            ({"request": {}, "unused": "synthetic"}, "application/json"),
            ({"request": "{}"}, "application/json"),
            ({"request": {}}, "application/x-www-form-urlencoded"),
            (None, "application/json"),
        ):
            with self.subTest(mime=mime), self.assertRaises(ApiFault) as rejected:
                request_payload(body, mime)
            self.assertEqual((rejected.exception.status, rejected.exception.code), (400, "invalid_request"))

    def test_rejects_unknown_and_missing_fields_without_echo(self):
        for payload in ({"diagnosis": "Synthetic denied value"}, {}):
            with self.subTest(payload=payload), self.assertRaises(ApiFault) as rejected:
                closed_fields(payload, {"practice_id"}, {"birth_date"})
            self.assertEqual(rejected.exception.code, "invalid_request")
            self.assertNotIn("Synthetic denied value", str(rejected.exception))


class ScopeTokenTests(unittest.TestCase):
    def setUp(self):
        self.tokens = RegistryTokens(bytes(range(32)))
        self.scope = ["synthetic-practice", "synthetic-roster", "synthetic-cookie"]
        self.info = {"legal_name": {"single": "Synthetic Name"}, "birth_date": "1970-01-01"}

    def test_payload_is_opaque_and_only_same_purpose_and_scope_can_read_it(self):
        token = self.tokens.seal("search", self.scope, self.info)
        self.assertNotIn("Synthetic Name", token)
        self.assertEqual(self.tokens.open(token, "search", self.scope), self.info)
        for purpose, scope in (("register", self.scope), ("search", ["other-cookie"])):
            with self.assertRaises(ApiFault) as rejected:
                self.tokens.open(token, purpose, scope)
            self.assertEqual((rejected.exception.status, rejected.exception.code), (409, "refresh_search"))

    def test_modified_and_malformed_tokens_fail_closed(self):
        token = self.tokens.seal("search", self.scope, self.info)
        mutated = ("A" if token[0] != "A" else "B") + token[1:]
        for malformed in (mutated, "wrong", "", None):
            with self.assertRaises(ApiFault):
                self.tokens.open(malformed, "search", self.scope)

    def test_receipt_fingerprint_is_scoped_and_canonical(self):
        self.assertEqual(
            self.tokens.fingerprint("receipt", {"b": 1, "a": 2}),
            self.tokens.fingerprint("receipt", {"a": 2, "b": 1}),
        )
        self.assertNotEqual(
            self.tokens.fingerprint("receipt", self.info),
            self.tokens.fingerprint("search", self.info),
        )
