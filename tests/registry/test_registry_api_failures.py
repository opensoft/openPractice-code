"""Registry HTTP error responses remain private if the diagnostic sink fails."""

from contextlib import ExitStack
from importlib import import_module
from io import StringIO
import json
import logging
import sys
from unittest import TestCase
from unittest.mock import Mock, patch

import open_practice
import open_practice.registry as registry
import bench_acceptance as bench


class RegistryFailureTests(TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        site = self.site = Mock()
        site.PermissionError = PermissionError
        site.whitelist.side_effect = lambda **options: lambda handler: handler
        stack.enter_context(patch.dict(vars(open_practice)))
        stack.enter_context(patch.dict(vars(registry)))
        stack.enter_context(patch.dict(sys.modules, {"frappe": site, "frappe.utils": Mock()}))
        api = self.api = import_module("open_practice.registry.api.v1")
        stack.enter_context(patch.object(api, "frappe", site))
        stack.enter_context(patch.object(api, "require_staff_session"))
        stack.enter_context(patch.object(api, "authorize_request"))
        self.commit = stack.enter_context(patch.object(api.audit, "commit_and_anchor"))
        self.get_patient = stack.enter_context(patch.object(api.patients, "get_patient"))
        self.patient_id = "synthetic-protected-patient"
        self.details = self.patient_id + " " + bench.BROWSER_PATIENT_EMAIL
        self.get_patient.side_effect = RuntimeError(self.details)
        site.request.args = {}
        site.request.mimetype = "application/json"
        site.request.get_json.return_value = {"request": {"practice_id": "clinic", "patient_id": self.patient_id}}
        site.db.get_value.return_value = "clinic"

    def check_failure(self, expected_status=503, expected_code="temporarily_unavailable"):
        self.site.local.response = {}
        self.site.flags.disable_traceback = False
        self.site.db.rollback.reset_mock()
        result = self.api.read_patient()
        self.assertEqual(self.site.local.response, {"http_status_code": expected_status})
        self.assertTrue(self.site.flags.disable_traceback)
        self.assertEqual(result, {"status": "error", "request_id": result["request_id"], "code": expected_code})
        self.assertRegex(result["request_id"], r"^[a-f0-9]{32}$")
        bench.check_diagnostic_text("Response", json.dumps(result), self.patient_id)
        self.site.db.rollback.assert_called_once_with()
        self.commit.assert_not_called()
        return result["request_id"]

    def test_unavailable_logger_does_not_interrupt_rollback(self):
        self.site.logger.side_effect = OSError("synthetic log unavailable")
        self.check_failure()
        self.site.logger.assert_called_once_with("registry")

    def test_failed_log_write_does_not_interrupt_rollback(self):
        self.site.logger.return_value.error.side_effect = OSError("synthetic log unavailable")
        self.check_failure()
        self.site.logger.return_value.error.assert_called_once()

    def test_diagnostic_receives_only_safe_context_after_rollback(self):
        output = StringIO()
        logger = logging.Logger("registry")
        logger.addHandler(logging.StreamHandler(output))
        observations = []

        def record(*args):
            observations.append((self.site.db.rollback.call_count, sys.exc_info()[0]))
            logger.error(*args)

        self.site.logger.return_value.error.side_effect = record
        request_id = self.check_failure()
        self.assertEqual(observations, [(1, None)])
        bench.check_diagnostic_text("Registry log", output.getvalue(), self.patient_id)
        self.assertIn(request_id, output.getvalue())
        self.assertIn("RuntimeError", output.getvalue())

    def test_known_failures_keep_their_public_codes_without_logging_patient_details(self):
        for kind, status, code in (
            (PermissionError, 403, "permission_denied"),
            (self.api.patients.PatientNotFound, 404, "not_found"),
            (self.api.patients.PatientInputError, 400, "invalid_request"),
            (self.api.patients.PatientRevisionConflict, 409, "stale_revision"),
            (self.api.audit.AuditOutcomeIndeterminate, 503, "outcome_indeterminate"),
            (self.api.audit.AuditUnavailable, 503, "temporarily_unavailable"),
        ):
            with self.subTest(code=code):
                self.get_patient.side_effect = kind(self.details)
                self.check_failure(status, code)
        self.site.logger.assert_not_called()
