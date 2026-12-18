"""The upgrade fixture must detect a reset before a target-side write can mask it."""

import os
import sys
from contextlib import nullcontext
from importlib import import_module
from unittest import TestCase
from unittest.mock import MagicMock, patch

import bench_acceptance
import open_practice


class SessionPolicyUpgradeTest(TestCase):
    def setUp(self):
        self.framework = MagicMock()
        self.framework.db.exists.return_value = False
        self.framework.db.get_single_value.return_value = "00:15"
        self.framework.sessions.get_expiry_period.return_value = "00:15:00"
        self.enterContext(patch.dict(os.environ, REGISTRY_UPGRADE_IDLE_EXPIRY="00:15"))
        self.enterContext(patch.dict(vars(open_practice), frappe_practice_onboarding=MagicMock(),
                                     qa_staffing_results=MagicMock()))
        self.enterContext(patch.dict(sys.modules, {
            "frappe": self.framework, "frappe.installer": MagicMock(),
            "frappe.sessions": self.framework.sessions, "registry_bench_acceptance": bench_acceptance,
            "werkzeug.test": MagicMock(), "werkzeug.wrappers": MagicMock(),
        }))
        self.configure = self.enterContext(patch.object(bench_acceptance, "set_disposable_idle_expiry"))
        self.upgrade = import_module("practicelab_upgrade")
        self.enterContext(patch.object(self.upgrade, "site_context", return_value=nullcontext()))
        self.enterContext(patch.object(self.upgrade, "verify_target", side_effect=RuntimeError("passed policy gate")))
        self.enterContext(patch.object(sys, "argv", ["upgrade", "migrated", "--sites-path", "/synthetic"]))

    def test_source_provisions_the_policy(self):
        self.upgrade.configure_source()
        self.configure.assert_called_once_with(self.framework, "00:15")

    def test_target_reads_stored_and_effective_policy_without_repair(self):
        with self.assertRaisesRegex(RuntimeError, "passed policy gate"):
            self.upgrade.main()
        self.framework.db.get_single_value.assert_called_once_with("System Settings", "session_expiry", cache=False)
        self.framework.sessions.get_expiry_period.assert_called_once_with()
        self.configure.assert_not_called()

    def test_migration_cannot_hide_drift(self):
        for stored, effective, error in (
            ("170:00", "00:15:00", "Stored"),
            (None, "00:15:00", "Stored"),
            ("00:15", "170:00:00", "Effective"),
        ):
            with self.subTest(stored=stored, effective=effective):
                self.framework.db.get_single_value.return_value = stored
                self.framework.sessions.get_expiry_period.return_value = effective
                with self.assertRaisesRegex(AssertionError, error):
                    self.upgrade.main()
                self.configure.assert_not_called()
