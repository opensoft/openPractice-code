"""Default guarantor numbers are private and stable across role changes."""

from contextlib import ExitStack
from importlib import import_module
import json
import sqlite3
from pathlib import Path
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

import open_practice.registry as registry
from open_practice.registry import patients
from open_practice.registry.transport import ApiFault


class SelfGuarantorTests(TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.site = Mock()
        stack.enter_context(patch.dict(vars(registry)))
        stack.enter_context(patch.dict("sys.modules", {"frappe": self.site, "frappe.utils": Mock()}))
        self.g = import_module("open_practice.registry.guarantors")
        stack.enter_context(patch.object(self.g, "frappe", self.site))
        self.docs = []
        self.site.get_doc.side_effect = self.document
        self.site.db.get_value.side_effect = self.read
        self.prior = []
        self.account = None
        self.reserved = None
        self.contact = ("", "")
        self.site.db.sql.side_effect = self.projection
        self.site.get_all.side_effect = self.history

    def projection(self, query, args, *, as_dict):
        self.assertTrue(as_dict)
        self.assertNotIn("self_account_ref", query)
        role = self.docs[-1]
        self.assertEqual(args, (role["practice"], role["name"]))

        class Row(dict):
            __getattr__ = dict.__getitem__

        # Even an unexpected extra DB column must not be passed to staff.
        return [Row(role, practice_id=role["practice"], patient_id=role["name"], party_id=role["party"], office_id=role["office"],
                    revision=role["revision_token"], legal_name_json='{"single":"Synthetic Minor"}',
                    deactivated_on=None, reactivated_on=None, birth_date="2014-02-01",
                    **{key: None for key in patients.OPTIONAL_FIELDS})]

    def document(self, doc):
        def insert(*, ignore_permissions, set_name):
            self.docs.append(dict(doc, name=set_name))
            return SimpleNamespace(name=set_name)
        return SimpleNamespace(insert=insert)

    def read(self, table, filters, field, *, for_update):
        self.assertTrue(for_update)
        if table == self.g.ACCOUNT and filters == self.account:
            self.assertEqual(list(field), ["contact_kind", "contact_value"])
            return self.contact
        self.assertEqual(filters, {"practice": "clinic", "party": "person"})
        if table == self.g.ACCOUNT:
            self.assertEqual(field, "name")
            return self.account
        self.assertEqual((table, field), ("Registry Patient Role", "self_account_ref"))
        return self.reserved

    def history(self, table, *, filters, pluck, **kwargs):
        self.assertEqual((table, pluck), (self.g.ASSIGNMENT, "account_ref"))
        self.assertEqual(filters, {"practice": "clinic", "guarantor_party": "person"})
        return self.prior

    def register(self):
        role = patients._create_patient_role("clinic", "office", "person", {"administrative_sex": "unknown"})
        self.assertNotIn("self_account_ref", role)
        self.assertEqual(role["guarantor"], {"relationship": "self", "party_id": "person"})
        self.assertNotIn(self.docs[0].get("self_account_ref") or "sentinel", json.dumps(role))
        self.assertEqual([d["doctype"] for d in self.docs], ["Registry Patient Role"])
        return self.docs[0].get("self_account_ref")

    def test_default_has_a_private_number_before_any_dated_assignment(self):
        self.reserved = self.register()
        self.assertRegex(self.reserved or "", "^[a-f0-9]{32}$")
        self.assertNotIn(self.reserved, [self.docs[0]["name"], self.docs[0]["revision_token"]])
        self.assertEqual(self.g._account("clinic", "person"), self.reserved)
        self.assertEqual(self.docs[-1]["name"], self.reserved)
        self.assertNotIn("self_account_ref", patients.DEMOGRAPHICS)
        with self.assertRaises(patients.PatientInputError):
            patients.parse_changes({"self_account_ref": "replacement"})

    def test_reservation_does_not_bypass_a_verified_guarantor_contact(self):
        self.reserved = self.register()
        with self.assertRaises(ApiFault) as refused:
            self.g._account("clinic", "person", require_contact=True)
        self.assertEqual(refused.exception.code, "action_held")
        self.assertEqual(len(self.docs), 1)
        email = "synthetic-parent@registry.test"
        number = self.g._account("clinic", "person", ("email", email), require_contact=True)
        self.assertEqual(number, self.reserved)
        self.assertEqual(self.docs[-1]["contact_value"], email)

    def test_reuse_preserves_the_existing_number_and_contact(self):
        self.account = "known-account"
        self.reserved = self.register()
        self.assertEqual(self.reserved, self.account)
        self.assertEqual(self.g._account("clinic", "person"), self.account)
        self.assertEqual(len(self.docs), 1)

    def test_preserve_legacy_assignment_and_hold_conflicting_numbers(self):
        self.prior = ["legacy"]
        self.reserved = self.register()
        self.assertEqual(self.reserved, "legacy")
        self.assertEqual(self.g._account("clinic", "person"), "legacy")
        self.account = "different"
        with self.assertRaises(ApiFault) as refused:
            self.g._account("clinic", "person")
        self.assertEqual(refused.exception.code, "action_held")
        self.account = None
        self.prior.append("another")
        with self.assertRaises(ApiFault):
            self.g._account("clinic", "person")
        self.assertEqual(len(self.docs), 2)

    def test_new_party_reserves_without_locking_missing_accounts(self):
        with patch.object(patients, "create_person", return_value=SimpleNamespace(name="person")):
            patients.create_patient("clinic", "office", {"administrative_sex": "unknown"})
        self.site.db.get_value.assert_not_called()
        self.site.get_all.assert_not_called()
        self.assertRegex(self.docs[0]["self_account_ref"], "^[a-f0-9]{32}$")

    def test_mismatched_reservation_is_held_even_when_both_sources_agree(self):
        self.account = "account"
        self.prior = ["account"]
        self.reserved = "different"
        with self.assertRaises(ApiFault) as refused:
            self.g._account("clinic", "person")
        self.assertEqual((refused.exception.status, refused.exception.code), (409, "action_held"))
        self.assertFalse(self.docs)
        self.site.db.set_value.assert_not_called()

    def test_former_self_needs_contact_when_becoming_a_dependents_guarantor(self):
        self.account = self.reserved = "same"
        with self.assertRaises(ApiFault) as refused:
            self.g._account("clinic", "person", require_contact=True)
        self.assertEqual(refused.exception.code, "action_held")
        self.site.db.set_value.assert_not_called()
        email = "synthetic-verified@registry.test"
        self.assertEqual(self.g._account("clinic", "person", ("email", email), require_contact=True), "same")
        self.site.db.set_value.assert_called_once_with(
            self.g.ACCOUNT, "same", {"contact_kind": "email", "contact_value": email},
        )
        self.contact = ("email", email)
        self.g._account("clinic", "person", ("phone", "555-010-0100"), require_contact=True)
        self.assertEqual(self.site.db.set_value.call_count, 1)
        self.assertFalse(self.docs)

    def test_backfill_preserves_numbers_pages_and_replays_without_writes(self):
        migration = import_module("open_practice.patches.reserve_self_accounts")
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        db.executescript("""
            CREATE TABLE `tabRegistry Patient Role` (name PRIMARY KEY, practice, party, self_account_ref UNIQUE);
            CREATE TABLE `tabRegistry Guarantor Assignment` (practice, guarantor_party, account_ref);
            CREATE TABLE `tabRegistry Guarantor Account` (name PRIMARY KEY, practice, party);
            INSERT INTO `tabRegistry Patient Role` VALUES ('kept', 'clinic', 'known', 'unchanged');
            INSERT INTO `tabRegistry Patient Role` VALUES ('foreign', 'other', 'elsewhere', NULL);
            INSERT INTO `tabRegistry Guarantor Account` VALUES ('existing', 'clinic', 'party-001');
            INSERT INTO `tabRegistry Guarantor Assignment` VALUES ('clinic', 'party-002', 'legacy');
            INSERT INTO `tabRegistry Guarantor Assignment` VALUES ('clinic', 'party-002', 'legacy');
        """)
        db.executemany("INSERT INTO `tabRegistry Patient Role` VALUES (?, 'clinic', ?, NULL)",
                       [(f"role-{i:03}", f"party-{i:03}") for i in range(251)])
        writes = []

        def sql(statement, args):
            cursor = db.execute(statement.replace("FOR UPDATE", "").replace("%s", "?"), args)
            if statement.lstrip().startswith("UPDATE"):
                writes.append(cursor.rowcount)
            return cursor.fetchall()

        self.site.db.sql.side_effect = sql
        self.site.get_all.side_effect = None
        self.site.get_all.return_value = ["clinic"]
        self.site.db.get_value.side_effect = None
        self.site.db.get_value.return_value = "clinic"
        read = "SELECT name, self_account_ref FROM `tabRegistry Patient Role`"
        with patch.object(migration, "frappe", self.site):
            migration.execute()
            issued = dict(db.execute(read))
            self.assertEqual(issued["kept"], "unchanged")
            self.assertEqual(issued["role-001"], "existing")
            self.assertEqual(issued["role-002"], "legacy")
            self.assertIsNone(issued["foreign"])
            self.assertEqual(len({n for n in issued.values() if n}), 252)
            self.assertEqual(writes, [250, 1])
            migration.execute()
            self.assertEqual(dict(db.execute(read)), issued)
            self.assertEqual(writes, [250, 1])

    def test_number_is_private_and_unique_in_the_patient_schema(self):
        role = Path(patients.__file__).parents[1] / "open_practice/doctype/registry_patient_role"
        schema = json.loads((role / "registry_patient_role.json").read_text(encoding="utf-8"))
        field, = [f for f in schema["fields"] if f["fieldname"] == "self_account_ref"]
        self.assertEqual(field["fieldtype"], "Data")
        self.assertTrue(all(field.get(name) == 1 for name in ("hidden", "read_only", "unique", "no_copy")))
        self.assertEqual(schema["field_order"].count("self_account_ref"), 1)
