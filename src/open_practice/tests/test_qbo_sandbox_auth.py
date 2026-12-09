"""Credential-free regression tests for subscription selection in the sandbox runner."""

import json
from pathlib import Path
import subprocess
import unittest
from unittest.mock import patch

from scripts.qbo_sandbox import sandbox_auth


SUBSCRIPTION_ID = "12345678-1111-2222-3333-abcdefabcdef"
OTHER_ID = "87654321-1111-2222-3333-abcdefabcdef"
QA_ACCOUNT = {"id": SUBSCRIPTION_ID, "name": "Synthetic QA Subscription"}
LIST_ARGS = [
    "list", "--query", "[].{id:id,name:name}", "--output", "json", "--only-show-errors",
]
TOKEN_ARGS = [
    "get-access-token", "--subscription", SUBSCRIPTION_ID,
    "--resource", "https://vault.azure.net", "--query", "accessToken",
    "--output", "tsv", "--only-show-errors",
]


class SandboxSubscriptionTest(unittest.TestCase):
    def setUp(self):
        self.cli_python = Path("synthetic-python.exe").resolve()
        self.azure_account = [str(self.cli_python), "-m", "azure.cli", "account"]

    def vault(self, subscription):
        return sandbox_auth.SandboxVault("synthetic-vault", subscription, self.cli_python)

    def test_name_and_id_select_same_canonical_subscription(self):
        accounts = [QA_ACCOUNT, {"id": OTHER_ID, "name": SUBSCRIPTION_ID}]
        for selector in ("synthetic QA subscription", SUBSCRIPTION_ID.upper()):
            with self.subTest(selector=selector), patch.object(
                sandbox_auth.subprocess, "run",
                side_effect=[
                    subprocess.CompletedProcess([], 0, stdout=json.dumps(accounts)),
                    subprocess.CompletedProcess([], 0, stdout="synthetic-token\n"),
                ],
            ) as run:
                self.vault(selector)
                self.assertEqual(
                    [call.args[0] for call in run.call_args_list],
                    [self.azure_account + LIST_ARGS, self.azure_account + TOKEN_ARGS],
                )
                for call in run.call_args_list:
                    self.assertTrue(call.kwargs["capture_output"])
                    self.assertFalse(call.kwargs["shell"])

    def test_unresolved_or_invalid_selection_never_requests_a_token(self):
        cases = [
            ("Unknown QA", [QA_ACCOUNT]),
            ("--unrecognized", [QA_ACCOUNT]),
            ("Synthetic QA Subscription", [QA_ACCOUNT, {**QA_ACCOUNT, "id": OTHER_ID}]),
            ("Synthetic QA Subscription", [{**QA_ACCOUNT, "id": "invalid-id"}]),
        ]
        for selector, accounts in cases:
            with self.subTest(selector=selector, accounts=accounts), patch.object(
                sandbox_auth.subprocess, "run",
                return_value=subprocess.CompletedProcess([], 0, stdout=json.dumps(accounts)),
            ) as run:
                with self.assertRaises(sandbox_auth.SandboxOAuthError):
                    self.vault(selector)
                self.assertEqual([call.args[0] for call in run.call_args_list], [self.azure_account + LIST_ARGS])


if __name__ == "__main__":
    unittest.main()
