"""Wire dates, scoped capabilities, and closed commands for dated registry facts."""

from datetime import datetime, timezone
from unittest import TestCase

from open_practice.registry.fact_commands import (
    calendar_date,
    fact_capability,
    parse_fact_command,
    parse_read_date,
)
from open_practice.registry.transport import ApiFault


class DatedFactCommandTests(TestCase):
    def base(self):
        return {
            "practice_id": "synthetic-practice",
            "patient_id": "synthetic-patient",
            "expected_revision": "synthetic-revision",
            "fact_kind": "phone",
            "action": "create",
            "effective_on": "2026-05-15",
            "values": {"use": "home", "number": "+15550100100", "preferred": True},
        }

    def test_separate_contact_coverage_and_guarantor_grants(self):
        for kind in ("phone", "email", "postal_address"):
            self.assertEqual(fact_capability({"fact_kind": kind}), "patient.contact.update")
        self.assertEqual(fact_capability({"fact_kind": "coverage"}), "patient.coverage.update")
        self.assertEqual(fact_capability({"fact_kind": "guarantor_assignment"}), "patient.guarantor.update")

    def test_communication_instructions_use_their_own_grant(self):
        self.assertEqual(fact_capability({"fact_kind": "communication_instruction"}),
                         "patient.communication.update")

    def test_guarantor_instruction_scope_requires_the_reviewed_version_for_edits(self):
        scope = {**self.base(), "fact_kind": "communication_instruction", "relationship_id": "synthetic-assignment"}
        self.assertEqual(parse_fact_command(scope)["relationship_id"], "synthetic-assignment")
        revision = {**scope, "fact_id": "synthetic-instruction", "action": "revise"}
        versioned = {**revision, "expected_version_id": "synthetic-instruction-version"}
        self.assertEqual(parse_fact_command(versioned)["expected_version_id"], "synthetic-instruction-version")
        for invalid in (revision, {**scope, "fact_kind": "phone"}, {**scope, "expected_version_id": "unused"}):
            with self.subTest(invalid=invalid), self.assertRaises(ApiFault):
                parse_fact_command(invalid)

    def test_unknown_kinds_do_not_pass(self):
        for kind, code in (("notes", "invalid_request"),
                           (["phone"], "invalid_request")):
            with self.subTest(kind=kind), self.assertRaises(ApiFault) as stopped:
                fact_capability({"fact_kind": kind})
            self.assertEqual(stopped.exception.code, code)

    def test_commands_preserve_inclusive_same_day_dates(self):
        command = parse_fact_command({**self.base(), "effective_through": "2026-05-15"})
        self.assertEqual(command["effective_on"], command["effective_through"])
        self.assertEqual(command["values"], self.base()["values"])

    def test_invalid_dates_or_fields_are_rejected(self):
        for changes in (
            {"effective_on": "2026-02-30"},
            {"effective_on": "20260515"},
            {"effective_through": "2026-05-14"},
            {"effective_through": "2026-05-15T00:00:00"},
            {"clinical_note": "Synthetic unwanted value"},
            {"values": "Synthetic invalid"},
        ):
            with self.subTest(changes=changes), self.assertRaises(ApiFault):
                parse_fact_command({**self.base(), **changes})

    def test_id_and_values_follow_command_kind(self):
        for changes in (
            {"fact_id": "unexpected"},
            {"action": "revise"},
            {"action": "deactivate", "fact_id": "synthetic-fact"},
            {"action": "deactivate", "fact_id": "synthetic-fact", "values": None,
             "effective_through": "2026-05-16"},
        ):
            with self.subTest(changes=changes), self.assertRaises(ApiFault):
                parse_fact_command({**self.base(), **changes})
        valid = self.base()
        valid.pop("values")
        valid.update(action="deactivate", fact_id="synthetic-fact")
        self.assertEqual(parse_fact_command(valid)["fact_id"], "synthetic-fact")

    def test_server_calendar_day_runs_in_configured_zone(self):
        instant = datetime(2026, 5, 1, 2, 0, tzinfo=timezone.utc)
        self.assertEqual(calendar_date("America/La_Paz", now=instant), "2026-04-30")
        self.assertEqual(calendar_date("UTC", now=instant), "2026-05-01")

    def test_read_date_is_optional_or_strict_iso(self):
        self.assertIsNone(parse_read_date({}))
        self.assertEqual(parse_read_date({"as_of": "2026-04-30"}), "2026-04-30")
        with self.assertRaises(ApiFault):
            parse_read_date({"as_of": None})