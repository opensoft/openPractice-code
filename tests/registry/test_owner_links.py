"""Closed owner-link commands before the factual record is written."""

from unittest import TestCase

from open_practice.registry.owner_links import parse_record
from open_practice.registry.transport import ApiFault


RECORD = {
    "practice_id": "synthetic-practice",
    "action": "record",
    "owner_party_id": "synthetic-party",
    "effective_on": "2025-01-15",
    "source_ref": "synthetic-corporate-record",
}


class OwnerLinkCommands(TestCase):
    def test_record_accepts_only_factual_ownership_and_provenance(self):
        self.assertEqual(parse_record(RECORD), ("synthetic-party", "2025-01-15", "synthetic-corporate-record"))

    def test_caller_cannot_choose_the_organization_actor_recipe_or_bootstrap(self):
        for field in ("organization_party_id", "actor_roster", "actor_role", "first_record", "grants"):
            with self.subTest(field=field), self.assertRaises(ApiFault):
                parse_record({**RECORD, field: "synthetic-substitution"})

    def test_provenance_and_valid_date_are_required(self):
        for changed in ({"source_ref": ""}, {"effective_on": "2025-02-30"}, {"owner_party_id": ["synthetic"]}):
            with self.subTest(changed=changed), self.assertRaises(ApiFault):
                parse_record({**RECORD, **changed})
