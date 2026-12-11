"""Credential-free regression tests for subscription selection in the sandbox runner."""

import json
from pathlib import Path
import subprocess
import unittest
from unittest.mock import patch

from scripts.qbo_sandbox import sandbox_auth


SUBSCRIPTION_ID = "12345678-1111-2222-3333-abcdefabcdef"
OTHER_ID = "87654321-1111-2222-3333-abcdefabcdef"
TENANT_ID = "22222222-3333-4444-5555-abcdefabcdef"
OTHER_TENANT = "55555555-4444-3333-2222-abcdefabcdef"
QA_ACCOUNT = {"id": SUBSCRIPTION_ID, "name": "Synthetic QA Subscription"}
CONFIRMED_ACCOUNT = {"id": SUBSCRIPTION_ID, "state": "Enabled", "tenant": TENANT_ID}
ACCOUNT_TOKEN = {"subscription": SUBSCRIPTION_ID, "tenant": TENANT_ID, "accessToken": "synthetic-token"}
LIST_ARGS = [
    "list", "--query", "[].{id:id,name:name}", "--output", "json", "--only-show-errors",
]
SHOW_ARGS = [
    "show", "--subscription", SUBSCRIPTION_ID,
    "--query", "{id:id,state:state,tenant:tenantId}", "--output", "json", "--only-show-errors",
]
TOKEN_ARGS = [
    "get-access-token", "--subscription", SUBSCRIPTION_ID,
    "--resource", "https://vault.azure.net",
    "--query", "{subscription:subscription,tenant:tenant,accessToken:accessToken}",
    "--output", "json", "--only-show-errors",
]


class SandboxSubscriptionTest(unittest.TestCase):
    def setUp(self):
        self.cli_python = Path("synthetic-python.exe").resolve()
        self.azure_account = [str(self.cli_python), "-m", "azure.cli", "account"]

    def vault(self, subscription):
        return sandbox_auth.SandboxVault("synthetic-vault", subscription, self.cli_python)

    def test_name_and_id_select_same_canonical_subscription(self):
        accounts = [QA_ACCOUNT, {"id": OTHER_ID, "name": "Other subscription"}]
        for selector in ("synthetic QA subscription", SUBSCRIPTION_ID.upper()):
            with self.subTest(selector=selector), patch.object(
                sandbox_auth.subprocess, "run",
                side_effect=[
                    subprocess.CompletedProcess([], 0, stdout=json.dumps(accounts)),
                    subprocess.CompletedProcess([], 0, stdout=json.dumps(CONFIRMED_ACCOUNT)),
                    subprocess.CompletedProcess([], 0, stdout=json.dumps(ACCOUNT_TOKEN)),
                ],
            ) as run:
                self.vault(selector)
                self.assertEqual(
                    [call.args[0] for call in run.call_args_list],
                    [self.azure_account + args for args in (LIST_ARGS, SHOW_ARGS, TOKEN_ARGS)],
                )
                for call in run.call_args_list:
                    self.assertTrue(call.kwargs["capture_output"])
                    self.assertFalse(call.kwargs["shell"])

    def test_unresolved_or_invalid_selection_never_requests_a_token(self):
        cases = [
            ("Unknown QA", [QA_ACCOUNT]),
            (SUBSCRIPTION_ID, [{"id": OTHER_ID, "name": SUBSCRIPTION_ID}]),
            (SUBSCRIPTION_ID, [QA_ACCOUNT, {**QA_ACCOUNT, "name": "Duplicate UUID"}]),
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


    def test_cli_must_confirm_the_same_enabled_subscription_before_token_request(self):
        cases = (
            subprocess.CalledProcessError(1, SHOW_ARGS),
            subprocess.CompletedProcess([], 0, stdout=json.dumps({**CONFIRMED_ACCOUNT, "id": OTHER_ID})),
            subprocess.CompletedProcess([], 0, stdout=json.dumps({**CONFIRMED_ACCOUNT, "state": "Disabled"})),
            subprocess.CompletedProcess([], 0, stdout=json.dumps({**CONFIRMED_ACCOUNT, "tenant": None})),
            subprocess.CompletedProcess([], 0, stdout="[]"),
        )
        for result in cases:
            with self.subTest(result=result), patch.object(
                sandbox_auth.subprocess, "run",
                side_effect=[subprocess.CompletedProcess([], 0, stdout=json.dumps([QA_ACCOUNT])), result],
            ) as run:
                with self.assertRaisesRegex(sandbox_auth.SandboxOAuthError, "unique, enabled QA subscription"):
                    self.vault(SUBSCRIPTION_ID)
                self.assertEqual(
                    [call.args[0] for call in run.call_args_list],
                    [self.azure_account + LIST_ARGS, self.azure_account + SHOW_ARGS],
                )


    def test_refuses_token_with_changed_or_missing_account_context(self):
        for response in (
            {**ACCOUNT_TOKEN, "subscription": OTHER_ID},
            {**ACCOUNT_TOKEN, "tenant": OTHER_TENANT},
            {**ACCOUNT_TOKEN, "subscription": None},
        ):
            with self.subTest(response=response), patch.object(
                sandbox_auth.subprocess, "run",
                side_effect=[
                    subprocess.CompletedProcess([], 0, stdout=json.dumps([QA_ACCOUNT])),
                    subprocess.CompletedProcess([], 0, stdout=json.dumps(CONFIRMED_ACCOUNT)),
                    subprocess.CompletedProcess([], 0, stdout=json.dumps(response)),
                ],
            ) as run, patch.object(sandbox_auth, "build_opener") as opener:
                with self.assertRaises(sandbox_auth.SandboxOAuthError):
                    self.vault(SUBSCRIPTION_ID)
                self.assertEqual(
                    [call.args[0] for call in run.call_args_list],
                    [self.azure_account + args for args in (LIST_ARGS, SHOW_ARGS, TOKEN_ARGS)],
                )
                opener.assert_not_called()


if __name__ == "__main__":
    unittest.main()
