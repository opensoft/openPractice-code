"""Setup-to-registry binding with server-owned source and explicit grants."""

from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch


with patch.dict("sys.modules", {"frappe": Mock()}):
    from open_practice.registry import practice_binding


class PracticeBindingTests(TestCase):
    def setUp(self):
        self.frappe = Mock()
        self.setup = SimpleNamespace(
            name="synthetic-setup",
            modified="2026-12-05 19:00:00.000000",
            connection_status="Company connected",
            openhr_company="Synthetic external Company",
            openhr_site="synthetic-openhr",
            office_name="Synthetic primary office",
            office_address="1 Synthetic Way",
            legal_entity_name="Synthetic Practice LLC",
        )
        patcher = patch.object(practice_binding, "frappe", self.frappe)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_draft_and_unverified_company_do_not_create_registry_records(self):
        for status, company in (
            ("Practice saved", None),
            ("Connection unresolved", "Synthetic pending Company"),
            ("Company connected", None),
        ):
            with self.subTest(status=status, company=company):
                self.setup.connection_status = status
                self.setup.openhr_company = company
                self.frappe.db.get_value.return_value = self.setup
                self.assertIsNone(practice_binding.bind_completed_setup(self.setup.name))
        self.frappe.get_doc.assert_not_called()
        self.frappe.db.set_value.assert_not_called()

    def test_completed_source_creates_primary_scope_and_clinic_with_no_staff_grant(self):
        self.frappe.db.get_value.side_effect = [self.setup, None, None]

        def inserted(values):
            document = Mock()
            document.insert.return_value.name = {
                "Registry Practice": "opaque-practice",
                "Registry Office": "opaque-office",
                "Registry Party": "opaque-organization",
                "Registry Session Location": "opaque-clinic",
            }[values["doctype"]]
            return document

        self.frappe.get_doc.side_effect = inserted
        scope = practice_binding.bind_completed_setup(self.setup.name)
        self.assertEqual((scope.practice_id, scope.office_id), ("opaque-practice", "opaque-office"))
        self.assertEqual(
            [call.args[0]["doctype"] for call in self.frappe.get_doc.call_args_list],
            ["Registry Practice", "Registry Party", "Registry Office", "Registry Session Location"],
        )
        self.frappe.get_doc.assert_called_with(
            {"doctype": "Registry Session Location", "office": "opaque-office", "setup_source": self.setup.name},
        )
        self.assertTrue(self.frappe.db.get_value.call_args_list[0].kwargs["for_update"])
        self.frappe.db.set_value.assert_called_once_with(
            "Registry Practice", "opaque-practice",
            {"organization_party": "opaque-organization", "primary_office": "opaque-office"},
        )
        self.frappe.db.commit.assert_not_called()

    def test_replay_retains_opaque_scope_and_updates_source_revision_only(self):
        existing = SimpleNamespace(
            name="opaque-practice",
            primary_office="opaque-office",
            organization_party="opaque-organization",
            setup_source_revision="2026-12-04 19:00:00.000000",
        )
        self.frappe.db.get_value.side_effect = [
            self.setup, existing, "opaque-office", "opaque-organization", "opaque-clinic",
        ]
        scope = practice_binding.bind_completed_setup(self.setup.name)
        self.assertEqual((scope.practice_id, scope.office_id), ("opaque-practice", "opaque-office"))
        self.frappe.get_doc.assert_not_called()
        self.frappe.db.set_value.assert_called_once_with(
            "Registry Practice", "opaque-practice", "setup_source_revision", self.setup.modified,
        )

    def test_previously_bound_setup_backfills_missing_clinic_once(self):
        existing = SimpleNamespace(
            name="opaque-practice",
            primary_office="opaque-office",
            organization_party="opaque-organization",
            setup_source_revision=self.setup.modified,
        )
        self.frappe.db.get_value.side_effect = [
            self.setup, existing, "opaque-office", "opaque-organization", None,
        ]
        bound = practice_binding.bind_completed_setup(self.setup.name)
        self.frappe.get_doc.assert_called_once_with(
            {"doctype": "Registry Session Location", "office": "opaque-office", "setup_source": self.setup.name},
        )
        self.frappe.db.get_value.side_effect = [
            self.setup, existing, "opaque-office", "opaque-organization", "opaque-clinic",
        ]
        self.assertEqual(practice_binding.bind_completed_setup(self.setup.name), bound)
        self.assertEqual(self.frappe.get_doc.call_count, 1)
        self.frappe.db.set_value.assert_not_called()

    def test_replay_refuses_office_in_a_different_practice(self):
        existing = SimpleNamespace(
            name="opaque-practice",
            primary_office="office-from-other-practice",
            organization_party="opaque-organization",
            setup_source_revision=self.setup.modified,
        )
        self.frappe.db.get_value.side_effect = [self.setup, existing, None]
        with self.assertRaises(practice_binding.PracticeBindingError):
            practice_binding.bind_completed_setup(self.setup.name)
        self.frappe.get_doc.assert_not_called()
        self.frappe.db.set_value.assert_not_called()
