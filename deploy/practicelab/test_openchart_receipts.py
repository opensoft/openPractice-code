"""Exercise both OpenChart Actions scripts with the same offline Framework replies."""
from contextlib import nullcontext, redirect_stdout
from http.client import IncompleteRead
from io import StringIO
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from textwrap import dedent
import unittest
from unittest.mock import Mock, patch
from uuid import NAMESPACE_URL, uuid5

import openchart_sandbox as sandbox


WORKFLOWS = Path(__file__).resolve().parents[2] / ".github" / "workflows"
HEAD = "a" * 40
RUN = 37
ATTEMPT = 1
REPOSITORY = 1458083582
UID = str(uuid5(NAMESPACE_URL, f"api://opensoft-qa/openchart-billing/{REPOSITORY}/{RUN}/{ATTEMPT}/{HEAD}"))
MARKER = "SYNTHETIC-EXTRA-FIELD"


def completed():
    # The bridge validates the worker's run and returns it as the outer receipt ID.
    flags = ("created", "capability", "otherEncounterEmpty", "otherLinkDenied", "afterReleaseGone",
             "databaseRemoved", "databaseUserRemoved", "siteDirectoryRemoved", "providerVerified", "workerParked")
    proof = dict.fromkeys(flags, True)
    proof.update(head=HEAD, fingerprint="b" * 64, serviceDate="2026-11-20", diagnoses=["E11.9", "I10"],
                 version="2.0", workerPods=0, extra=MARKER)
    return dict(id=UID, head=HEAD, run=RUN, attempt=ATTEMPT, fingerprint=proof["fingerprint"], status="completed",
                results=[dict(status="completed", test="completed-office-visit", result=proof)])


def script(name):
    path = WORKFLOWS / f"openchart-{name}.yml"
    _, body = path.read_text(encoding="utf8").split("        run: |\n")
    return compile(dedent(body), str(path), "exec")


class WorkflowTest(unittest.TestCase):
    def run_job(self, name, replies, *, success=True, identity=()):
        job = dict(event="pull_request", path=".github/workflows/openchart-billing.yml",
                   head_sha=HEAD, id=RUN, run_attempt=ATTEMPT, conclusion="success")
        calls, statuses = [], []
        results = iter(replies)
        identities = iter(identity)

        def respond(request, timeout):
            url = request if isinstance(request, str) else request.full_url
            code = 200
            if url.startswith("https://api.github.com/"):
                statuses.append(json.loads(request.data)["state"])
                code, body = 201, {}
            elif url.startswith("https://identity.example.test/"):
                calls.append("identity")
                body = next(identities)
            else:
                self.assertIn("/qaframework/ci/openchart/runs", url)
                method = "GET" if isinstance(request, str) else request.get_method()
                if method == "GET":
                    self.assertTrue(url.endswith(f"/{UID}/{HEAD}"))
                calls.append(method)
                body = next(results)
            if isinstance(body, OSError):
                raise body
            response = Mock(status=code)
            if isinstance(body, IncompleteRead):
                response.read.side_effect = body
            else:
                response.read.return_value = body if isinstance(body, bytes) else json.dumps(body).encode()
            return nullcontext(response)

        with TemporaryDirectory() as folder:
            event, summary = Path(folder, "event.json"), Path(folder, "summary.md")
            event.write_text(json.dumps(dict(workflow_run=job, repository=dict(id=REPOSITORY))), encoding="utf8")
            env = dict(HEAD_SHA=HEAD, PR_NUMBER="42", FORK="false" if identity else "true",
                       GITHUB_RUN_ID=str(RUN), GITHUB_RUN_ATTEMPT=str(ATTEMPT), GITHUB_EVENT_PATH=str(event),
                       GITHUB_STEP_SUMMARY=str(summary), STATUS_TOKEN="synthetic",
                       ACTIONS_ID_TOKEN_REQUEST_URL="https://identity.example.test/?qa=1",
                       ACTIONS_ID_TOKEN_REQUEST_TOKEN="synthetic")
            output = StringIO()
            with patch.dict(os.environ, env, clear=True), patch("time.sleep"), redirect_stdout(output), \
                    patch("urllib.request.build_opener") as opener:
                opener.return_value.open.side_effect = respond
                if success:
                    exec(script(name), {})
                else:
                    with self.assertRaises(SystemExit):
                        exec(script(name), {})
            if name == "receipt":
                self.assertEqual(statuses, ["success" if success else "failure"])
            else:
                self.assertEqual(summary.exists(), success)
            if summary.exists():
                self.assertNotIn(MARKER, summary.read_text())
            self.assertNotIn(MARKER, output.getvalue())
        return calls

    def test_both_jobs_accept_framework_proof_without_logging_extra_fields(self):
        for name in ("billing", "receipt"):
            with self.subTest(name=name):
                self.run_job(name, [completed()])

    def test_only_integer_zero_proves_worker_cleanup(self):
        for value in (False, 0.0, None, 1):
            for name in ("billing", "receipt"):
                with self.subTest(name=name, value=value):
                    row = completed()
                    row["results"][0]["result"]["workerPods"] = value
                    self.run_job(name, [row], success=False)

    def test_attempt_and_ownership_must_match(self):
        for name in ("billing", "receipt"):
            for change in ({"attempt": True}, {"attempt": 2}, {"run": float(RUN)}, {"head": "c" * 40}):
                with self.subTest(name=name, change=change):
                    self.run_job(name, [{**completed(), **change}], success=False)

    def test_ambiguous_submission_reconciles_without_resubmitting(self):
        for first in (IncompleteRead(b""), b'{"status":', b"\xff"):
            with self.subTest(reply=first):
                self.assertEqual(self.run_job("billing", [first, completed()]), ["POST", "GET"])

    def test_identity_read_failure_precedes_any_submission(self):
        for first in (ConnectionResetError(), IncompleteRead(b""), b"{"):
            with self.subTest(reply=first):
                calls = self.run_job("billing", [completed()], identity=[first, {"value": "synthetic"}])
                self.assertEqual(calls, ["identity", "identity", "POST"])

    def test_failed_lookups_report_failure_once(self):
        self.assertEqual(self.run_job("receipt", [IncompleteRead(b"")] * 3, success=False), ["GET"] * 3)
        self.assertEqual(self.run_job("receipt", [IncompleteRead(b""), completed()]), ["GET", "GET"])


class SandboxTest(unittest.TestCase):
    def test_release_requires_exact_boolean_cleanup_flags(self):
        for value in (1, 1.0, False, None):
            with self.subTest(value=value):
                result = dict(databaseRemoved=value, databaseUserRemoved=True, siteDirectoryRemoved=True)
                sandbox_response = json.dumps(result).encode()
                invalid = json.dumps(dict(run=UID, version="invalid", pin="invalid", releaseToken="test")).encode()
                transport = Mock(side_effect=[(201, invalid), (200, sandbox_response)])
                with self.assertRaisesRegex(RuntimeError, "^release$"):
                    sandbox.run(UID, transport)
                self.assertEqual([call.args[0] for call in transport.call_args_list], ["/create", "/release"])
