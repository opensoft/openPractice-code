"""Closed owner-link commands before the factual record is written."""

from unittest import TestCase

from open_practice.registry.owner_links import parse_change, parse_end, parse_record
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


    def test_ordinary_end_requires_lineage_revision_and_an_allowed_reason(self):
        payload = {
            "practice_id": "synthetic-practice", "action": "end", "owner_link_id": "synthetic-link",
            "expected_revision": "synthetic-revision", "effective_on": "2025-03-01",
            "reason_code": "ownership_ended", "source_ref": "synthetic-ownership-change",
        }
        parsed = parse_end(payload)
        self.assertEqual(parsed[:3], ("synthetic-link", "synthetic-revision", "2025-03-01"))
        for invalid in ({**payload, "reason_code": "other"}, {**payload, "expected_revision": ""}):
            with self.subTest(invalid=invalid), self.assertRaises(ApiFault):
                parse_end(invalid)
        with self.assertRaises(ApiFault) as held:
            parse_end({**payload, "reason_code": "recorded_in_error"})
        self.assertEqual(held.exception.code, "action_held")


    def test_dated_owner_change_keeps_the_link_identity_and_requires_evidence(self):
        payload = {
            "practice_id": "synthetic-practice", "action": "change", "owner_link_id": "synthetic-link",
            "expected_revision": "synthetic-revision", "effective_on": "2025-03-01",
            "source_ref": "synthetic-verified-date",
        }
        self.assertEqual(parse_change(payload), (
            "synthetic-link", "synthetic-revision", "2025-03-01", "synthetic-verified-date",
        ))
        for invalid in (
            {"owner_party_id": "substitute"}, {"effective_on": "2025-02-30"}, {"source_ref": ""},
            {"expected_revision": ""}, {"first_record": True},
        ):
            with self.subTest(invalid=invalid), self.assertRaises(ApiFault):
                parse_change({**payload, **invalid})
