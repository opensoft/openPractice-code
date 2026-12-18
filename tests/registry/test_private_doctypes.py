"""App-owned registry and billing data must have no implicit Desk grants."""

from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

from open_practice import hooks

with patch.dict("sys.modules", {"frappe": Mock()}):
    from open_practice import private_doctypes as private


def grant(**changes):
    return dict({
        "name": "fixture-grant", "parent": "Registry Party", "role": "System Manager",
        "read": 1, "write": 1, "create": 1, "delete": 1, "report": 1,
        "export": 1, "share": 1, "print": 1, "email": 1,
    }, **changes)


class PrivateDocTypeTests(TestCase):
    def setUp(self):
        self.frappe = Mock(ValidationError=ValueError)
        patcher = patch.object(private, "frappe", self.frappe)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.owned = sorted(private.private_names())
        self.frappe.db.get_value.return_value = None

    def test_shipped_scope_and_lifecycle(self):
        self.assertEqual(len(self.owned), 48)
        self.assertEqual(sum(name.startswith("Registry ") for name in self.owned), 41)
        for name in ("OpenPractice Claim PHI Snapshot", "OpenPractice Signup Request",
                     "OpenPractice Claim Acknowledgment", "Registry Party"):
            self.assertIn(name, self.owned)
        for name in ("OpenPractice Desk Patient", "OpenPractice Billing Case", "OpenPractice Billing Charge"):
            self.assertNotIn(name, self.owned)
        target = "open_practice.private_doctypes.reconcile"
        self.assertEqual(hooks.after_install[0], target)
        self.assertEqual(hooks.after_migrate[0], target)
        self.assertEqual(hooks.doc_events["DocType"]["before_insert"],
                         "open_practice.private_doctypes.before_insert")

    def document(self, **changes):
        data = dict({"name": "Registry Party", "module": "Open Practice", "permissions": [grant()]}, **changes)
        return SimpleNamespace(get=data.get, set=Mock())

    def test_insert_removes_only_the_generated_grant(self):
        doc = self.document()
        private.before_insert(doc)
        doc.set.assert_called_once_with("permissions", [])
        for changes in ({"custom": 1}, {"istable": 1}, {"module": "Other"}, {"permissions": []},
                        {"name": "OpenPractice Desk Patient"}, {"name": "Registry Unrelated"}):
            doc = self.document(**changes)
            private.before_insert(doc)
            doc.set.assert_not_called()

    def test_changed_or_ambiguous_permission_requires_review(self):
        for rows in ([grant(role="All")], [grant(if_owner=1)], [grant(export=0)], [grant(), grant()]):
            doc = self.document(permissions=rows)
            with self.assertRaises(ValueError):
                private.before_insert(doc)
            doc.set.assert_not_called()

    def test_first_install_repairs_only_known_rows_and_replay_writes_nothing(self):
        rows = [grant(), grant(name="second", parent="Registry Office")]
        self.frappe.db.get_values.side_effect = [self.owned, rows, self.owned, []]
        private.reconcile()
        private.reconcile()
        self.frappe.db.delete.assert_called_once_with("DocPerm", {
            "parent": ["in", self.owned], "name": ["in", ["fixture-grant", "second"]],
            "parenttype": "DocType", "parentfield": "permissions",
        })
        self.assertEqual(self.frappe.clear_cache.call_count, 2)
        for name in ("Registry Party", "Registry Office"):
            self.frappe.clear_cache.assert_any_call(doctype=name)
        locks = self.frappe.db.get_values.call_args_list
        self.assertEqual([inv.args[0] for inv in locks], ["DocType", "DocPerm"] * 2)
        for invocation in locks + self.frappe.db.get_value.call_args_list:
            self.assertIs(invocation.kwargs["for_update"], True)
        self.frappe.db.commit.assert_not_called()

    def test_ownership_mismatch_custom_or_changed_grants_do_not_get_deleted(self):
        for owned, custom, rows in (([], False, []), (self.owned, True, []),
                                    (self.owned, False, [grant(), grant(name="duplicate")]),
                                    (self.owned, False, [grant(role="All")])):
            self.frappe.db.get_values.side_effect = [owned, rows]
            self.frappe.db.get_value.return_value = custom
            with self.assertRaises(ValueError):
                private.reconcile()
            self.frappe.db.delete.assert_not_called()

    def test_custom_grant_prevents_removal_of_generated_grants(self):
        def lock_rows(doctype, *args, **kwargs):
            if doctype == "DocType":
                return self.owned
            # Simulate another writer committing an override during the wait.
            self.frappe.db.get_value.return_value = "custom-grant"
            return [grant()]

        self.frappe.db.get_values.side_effect = lock_rows
        with self.assertRaises(ValueError):
            private.reconcile()
        self.frappe.db.get_value.assert_called_once_with(
            "Custom DocPerm", {"parent": ["in", self.owned]}, "name", for_update=True,
        )
        self.frappe.db.delete.assert_not_called()

    def test_remaining_direct_permission_stops_migration(self):
        for late_table in ("DocPerm", "Custom DocPerm"):
            with self.subTest(late_table=late_table):
                self.frappe.db.reset_mock()
                self.frappe.db.get_values.side_effect = [self.owned, [grant()]]

                def late_grant(doctype, filters, fieldname, *, for_update, expected=late_table):
                    self.assertIs(for_update, True)
                    self.assertEqual(filters["parent"], ["in", self.owned])
                    self.assertEqual(fieldname, "name")
                    if self.frappe.db.delete.called and doctype == expected:
                        return "late-grant"
                    return None

                self.frappe.db.get_value.side_effect = late_grant
                with self.assertRaises(ValueError):
                    private.reconcile()
                self.frappe.db.delete.assert_called_once()
