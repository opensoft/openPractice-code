"""A neutral openPractice policy must not block or short-circuit another permission check."""

from importlib import import_module
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

from open_practice import hooks


class ControllerPermissionTests(TestCase):
    targets = (
        ("OpenPractice Claim Batch",
         "open_practice.open_practice.doctype.openpractice_claim_batch.openpractice_claim_batch",
         "registry_batch_has_permission", "ptype"),
        ("OpenPractice Billing Case", "open_practice.desk_billing", "registry_case_has_permission", "ptype"),
        ("OpenPractice Desk Appointment",
         "open_practice.open_practice.doctype.openpractice_desk_appointment.openpractice_desk_appointment",
         "legacy_has_permission", "permission_type"),
    )

    def test_controller_versions_keep_neutral_and_denied_results_distinct(self):
        for doctype, module, policy, action in self.targets:
            path, method = hooks.has_permission[doctype].rsplit(".", 1)
            callback = getattr(import_module(path), method)
            for version, neutral in (("15.128.0", None), ("16.65.0", True)):
                for decision, expected in ((None, neutral), (False, False)):
                    for operation in ("read", "write", "submit"):
                        with self.subTest(doctype=doctype, version=version, decision=decision, op=operation):
                            rule = Mock(return_value=decision)
                            doc = SimpleNamespace(doctype=doctype)
                            with patch.dict("sys.modules", {
                                "frappe": SimpleNamespace(__version__=version),
                                module: SimpleNamespace(**{policy: rule}),
                            }):
                                self.assertIs(callback(doc, user="fixture", ptype=operation), expected)
                            rule.assert_called_once_with(doc, user="fixture", **{action: operation})
