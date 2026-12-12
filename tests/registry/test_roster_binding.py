"""PR-15 synthetic identities on the private roster."""

import json
from pathlib import Path
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

from open_practice.registry import owner_links
from open_practice.registry.transport import ApiFault


class Document(SimpleNamespace):
    def get_doc_before_save(self):
        return getattr(self, "previous", None)

    def get(self, field):
        return getattr(self, field, None)


with patch.dict("sys.modules", {
    "frappe": Mock(), "frappe.utils": Mock(), "frappe.model.document": SimpleNamespace(Document=Document),
}):
    from open_practice.open_practice.doctype.registry_roster_binding import registry_roster_binding as roster
    from open_practice.registry import frappe_context, identity_reviews, lifecycle, removal_scope


class RosterBindingTests(TestCase):
    def setUp(self):
        self.frappe = Mock()
        self.frappe.throw.side_effect = ValueError
        patcher = patch.object(roster, "frappe", self.frappe)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_party_is_mandatory_only_for_humans(self):
        meta = json.loads(Path(roster.__file__).with_suffix(".json").read_text(encoding="utf-8"))
        fields = {field["fieldname"]: field for field in meta["fields"]}
        self.assertFalse(fields["party_id"].get("reqd"))
        self.assertEqual(fields["party_id"]["mandatory_depends_on"], "eval:doc.actor_kind == 'human'")
        self.assertEqual(fields["actor_kind"]["reqd"], 1)
        self.assertEqual(meta["permissions"], [])

    def test_agents_and_integrations_have_no_party_and_keep_their_sponsor(self):
        for kind in ("agent", "integration"):
            for fields in ({}, {"party_id": ""}, {"party_id": None}):
                with self.subTest(kind=kind, fields=fields):
                    doc = roster.RegistryRosterBinding(actor_kind=kind, sponsor_roster="staff", **fields)
                    doc.validate()
                    self.assertIsNone(doc.party_id)
                    self.assertEqual(doc.sponsor_roster, "staff")
        self.assertEqual(self.frappe.mock_calls, [])

    def test_nonhuman_cannot_borrow_a_party(self):
        for kind in ("agent", "integration", "unknown"):
            with self.subTest(kind=kind), self.assertRaises(ValueError):
                roster.RegistryRosterBinding(actor_kind=kind, party_id="staff-party").validate()

    def test_human_requires_one_opaque_party_reference(self):
        doc = roster.RegistryRosterBinding(actor_kind="human", party_id="staff-party", practice="practice")
        self.frappe.db.get_value.return_value = "staff-party"
        doc.validate()
        self.frappe.db.get_value.assert_called_once_with(
            "Registry Party", {"name": "staff-party", "practice": "practice", "kind": "person"}, "name", for_update=True,
        )
        self.assertEqual(doc.party_id, "staff-party")
        for value in (None, "", " ", "staff-party,second-party"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                roster.RegistryRosterBinding(actor_kind="human", party_id=value).validate()

    def test_person_must_exist_in_the_binding_practice(self):
        people = {("practice", "payer", "organization"), ("other", "foreign", "person"),
                  ("practice", "staff-party", "person")}

        def lookup(table, filters, field, **kwargs):
            key = (filters["practice"], filters["name"].casefold(), filters["kind"])
            return key[1] if key in people else None

        self.frappe.db.get_value.side_effect = lookup
        for party in ("unknown", "payer", "foreign", "STAFF-Party"):
            with self.subTest(party=party), self.assertRaises(ValueError):
                roster.RegistryRosterBinding(actor_kind="human", party_id=party, practice="practice").validate()

    def test_existing_grants_cannot_transfer_between_actor_kinds(self):
        for before, after, party in (("agent", "human", "staff-party"), ("human", "integration", None)):
            with self.subTest(before=before), self.assertRaises(ValueError):
                roster.RegistryRosterBinding(
                    actor_kind=after, party_id=party, previous=SimpleNamespace(actor_kind=before)
                ).validate()


class RosterReadTests(TestCase):
    def test_notice_reader_requires_a_single_active_human_binding(self):
        staff = SimpleNamespace(name="staff", user="login", actor_kind="human", party_id="party", active=1)
        other = SimpleNamespace(name="other", user="login", actor_kind="agent", party_id=None, active=1)

        def lookup(table, filters, fields, **kwargs):
            if table == "Registry Roster Binding":
                self.assertEqual(filters["user"], "login")
                return [row for row in rows if row.active == filters["active"]
                        and row.actor_kind == filters.get("actor_kind", row.actor_kind)]
            if table == "User":
                return [("login",)]
            return [SimpleNamespace(roster_binding=name, role="outside_accountant")
                    for name in filters["roster_binding"][1]]

        site = Mock()
        site.db.get_values.side_effect = lookup
        with patch.dict("sys.modules", {"frappe": site, frappe_context.__name__: frappe_context}), patch.object(
            frappe_context, "require_staff_session", return_value="login",
        ):
            for kind in ("agent", "integration"):
                other.actor_kind = kind
                other.user = "LOGIN" if kind == "integration" else "login"
                other.active = 1
                for rows in ([other], [staff, other]):
                    for locked in (False, True):
                        with self.subTest(kind=kind, locked=locked, size=len(rows)):
                            with self.assertRaises(ApiFault) as err:
                                owner_links.notice_reader("practice", for_update=locked)
                            self.assertEqual(err.exception.status, 403)
                other.active = 0
                self.assertEqual(owner_links.notice_reader("practice").roster_id, "staff")

    def test_legacy_nonhuman_party_does_not_imply_a_staff_role(self):
        site = Mock()
        site.db.sql.return_value = []
        patient = {"practice_id": "practice", "party_id": "party", "patient_id": "patient"}
        party = SimpleNamespace(name="party", legal_name_json="{}", birth_date=None)

        def matches(table, filters, *args, **kwargs):
            if table != "Registry Roster Binding":
                return []
            self.assertEqual((filters["practice"], filters["party_id"]), ("practice", "party"))
            if filters.get("actor_kind", kind) == kind and filters.get("active", active) == active:
                return [("binding",)]
            return []

        site.db.exists.side_effect = site.db.get_values.side_effect = matches
        with patch.object(identity_reviews, "frappe", site), patch.object(lifecycle, "frappe", site), \
                patch.object(removal_scope, "frappe", site), patch.object(owner_links, "_party_links", return_value=[]), \
                patch.object(lifecycle, "retirement_evidence", return_value=None), \
                patch.object(lifecycle.gateway_handoff, "_read_evidence", return_value=None):
            for kind in ("agent", "integration", "human"):
                for active in (0, 1):
                    with self.subTest(kind=kind, active=active):
                        staff = kind == "human"
                        side = identity_reviews._party_side("practice", party, [])
                        self.assertEqual("staff" in side["role_kinds"], staff and active)
                        work = list(lifecycle._other_roles(patient, "2025-01-01"))
                        self.assertEqual(("staff", "binding") in work, staff and active)
                        retained = list(removal_scope._party_roles("practice", "party", "patient"))
                        self.assertEqual("staff" in retained, staff)
