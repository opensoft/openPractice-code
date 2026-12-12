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
        self.frappe.get_all.return_value = self.owned
        self.frappe.db.exists.return_value = False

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
        self.frappe.db.get_values.side_effect = [rows, []]
        private.reconcile()
        private.reconcile()
        self.frappe.db.delete.assert_called_once_with("DocPerm", {
            "parent": ["in", self.owned], "name": ["in", ["fixture-grant", "second"]],
            "parenttype": "DocType", "parentfield": "permissions",
        })
        self.assertEqual(self.frappe.clear_cache.call_count, 2)
        for name in ("Registry Party", "Registry Office"):
            self.frappe.clear_cache.assert_any_call(doctype=name)
        for invocation in self.frappe.db.get_values.call_args_list:
            self.assertIs(invocation.kwargs["for_update"], True)
        self.frappe.db.commit.assert_not_called()

    def test_ownership_mismatch_custom_or_changed_grants_do_not_get_deleted(self):
        for owned, custom, rows in (([], False, []), (self.owned, True, []),
                                    (self.owned, False, [grant(), grant(name="duplicate")]),
                                    (self.owned, False, [grant(role="All")])):
            self.frappe.get_all.return_value = owned
            self.frappe.db.get_values.return_value = rows
            self.frappe.db.exists.return_value = custom
            with self.assertRaises(ValueError):
                private.reconcile()
            self.frappe.db.delete.assert_not_called()

    def test_custom_grant_prevents_removal_of_generated_grants(self):
        self.frappe.db.exists.return_value = True
        self.frappe.db.get_values.return_value = [grant()]
        with self.assertRaises(ValueError):
            private.reconcile()
        self.frappe.db.exists.assert_called_once_with("Custom DocPerm", {"parent": ["in", self.owned]})
        self.frappe.db.get_values.assert_not_called()
        self.frappe.db.delete.assert_not_called()

    def test_remaining_direct_permission_stops_migration(self):
        self.frappe.db.get_values.return_value = []
        self.frappe.db.exists.side_effect = [False, True]
        with self.assertRaises(ValueError):
            private.reconcile()
