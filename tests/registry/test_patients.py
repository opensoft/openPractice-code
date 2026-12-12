"""Tests for closed administrative patient inputs and exact match identity."""

from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from open_practice.registry import patients


class PatientInputsTest(unittest.TestCase):
    def setUp(self):
        self.registration = {
            "legal_name": {
                "family": "Synthetic Hernández",
                "given": ["Synthetic Álex", "Synthetic Middle"],
                "suffix": "III",
            },
            "birth_date": "1992-02-29",
            "administrative_sex": "unknown",
        }

    def test_preserves_spelling_and_compares_only_first_given_and_family(self):
        original = patients.parse_registration(self.registration)
        matched = patients.parse_identity(
            {"family": "synthetic  HERNA\u0301NDEZ", "given": ["synthetic  A\u0301LEX", "Synthetic Different"]},
            "1992-02-29",
        )
        self.assertEqual(original["legal_name"], self.registration["legal_name"])
        for part in [*original["legal_name"]["given"], original["legal_name"]["family"]]:
            self.assertTrue(part.startswith("Synthetic "))
        self.assertEqual(original["match_key"], matched["match_key"])

    def test_exact_matching_respects_meaningful_accents_and_punctuation(self):
        baseline = patients.parse_identity({"single": "Synthetic Ál-ex"}, "1992-02-29")
        for legal_name in (
            {"single": "Synthetic Al-ex"},
            {"single": "Synthetic Álex"},
        ):
            with self.subTest(legal_name=legal_name):
                candidate = patients.parse_identity(legal_name, "1992-02-29")
                self.assertNotEqual(candidate["match_key"], baseline["match_key"])

    def test_same_display_text_in_single_and_structured_names_does_not_merge(self):
        parts = {"family": "Synthetic Ál-ex", "given": ["Synthetic Given"]}
        display = f"{parts['given'][0]} {parts['family']}"
        single = patients.parse_identity({"single": display}, "1992-02-29")
        structured = patients.parse_identity(parts, "1992-02-29")
        self.assertNotEqual(single["match_key"], structured["match_key"])

    def test_single_legal_name_and_optional_reported_fields_remain_independent(self):
        values = patients.parse_registration({
            "legal_name": {"single": "Synthetic Álex"},
            "birth_date": "1992-02-29",
            "administrative_sex": "other",
            "preferred_name": "Synthetic Avery",
            "preferred_language": "zh-Hant-TW",
            "gender_identity": "Synthetic Self Report",
            "pronouns": "they/them",
        })
        self.assertEqual(values["legal_name"], {"single": "Synthetic Álex"})
        self.assertEqual(values["administrative_sex"], "other")
        self.assertEqual(values["gender_identity"], "Synthetic Self Report")
        self.assertEqual(values["pronouns"], "they/them")
        self.assertEqual(values["preferred_language"], "zh-Hant-TW")

    def test_optional_reported_identity_is_not_inferred_from_administrative_sex(self):
        record = patients.parse_registration(self.registration)
        self.assertNotIn("gender_identity", record)
        self.assertNotIn("pronouns", record)

    def test_structured_name_normalizes_first_given_as_a_list(self):
        values = patients.parse_identity(
            {"family": "Synthetic Hernández", "given": "Synthetic Álex"}, "1992-02-29"
        )
        self.assertEqual(values["legal_name"]["given"], ["Synthetic Álex"])

    def test_rejects_invalid_calendar_dates_and_ambiguous_or_open_name_fields(self):
        for bad_date in ("19920229", "1991-02-29", "1992-2-29", None):
            with self.subTest(bad_date=bad_date):
                with self.assertRaises(patients.PatientInputError):
                    patients.parse_identity({"single": "Synthetic"}, bad_date)
        for legal_name in (
            {"single": "", "family": "Synthetic"},
            {"single": "Synthetic", "suffix": "Jr"},
            {"single": "Synthetic\x00Name"},
            {"family": "Synthetic", "given": []},
            {"family": "Synthetic", "given": ["Synthetic", None]},
            {"family": "Synthetic", "given": ["Synthetic"], "aliases": ["Synthetic Alias"]},
        ):
            with self.subTest(legal_name=legal_name):
                with self.assertRaises(patients.PatientInputError):
                    patients.parse_identity(legal_name, "1992-02-29")

    def test_unknown_and_clinical_fields_never_enter_demographic_projection(self):
        for field in ("diagnosis", "sex_assigned_at_birth", "sexual_orientation", "encounter", "office_id", "match_check"):
            with self.subTest(field=field):
                with self.assertRaises(patients.PatientInputError):
                    patients.parse_registration({**self.registration, field: "synthetic excluded"})
                with self.assertRaises(patients.PatientInputError):
                    patients.parse_changes({field: "synthetic excluded"})

    def test_administrative_sex_and_language_are_closed(self):
        for field, value in (
            ("administrative_sex", "UNKNOWN"),
            ("administrative_sex", []),
            ("preferred_language", "en_US"),
            ("preferred_language", "en-US-abcde-abcde"),
            ("preferred_language", "en-a-foo-a-bar"),
        ):
            with self.subTest(field=field, value=value):
                with self.assertRaises(patients.PatientInputError):
                    patients.parse_registration({**self.registration, field: value})

    def test_updates_can_clear_optional_fields_without_clearing_required_fields(self):
        self.assertEqual(
            patients.parse_changes({"preferred_name": None, "pronouns": "they/them"}),
            {"preferred_name": None, "pronouns": "they/them"},
        )
        for change in ({}, {"birth_date": None}, {"administrative_sex": None}, {"legal_name": None}):
            with self.subTest(change=change):
                with self.assertRaises(patients.PatientInputError):
                    patients.parse_changes(change)


class PartyMatchGuardTest(unittest.TestCase):
    def test_nonpatient_guard_queries_same_practice_and_exact_or_missing_birth_date(self):
        identity = patients.parse_identity({"single": "Synthetic Álex"}, "1992-02-29")
        db = Mock()
        db.sql.return_value = [("synthetic-opaque-party",)]
        with patch.dict("sys.modules", {"frappe": SimpleNamespace(db=db)}):
            matches = patients.nonpatient_match_ids("synthetic-practice", identity, after="prior-id", limit=25)
        self.assertEqual(matches, ["synthetic-opaque-party"])
        query, parameters = db.sql.call_args.args
        self.assertEqual(parameters, ["synthetic-practice", identity["match_key"], identity["birth_date"], "prior-id", 25])
        for fragment in (
            "party.practice = %s",
            "party.kind = 'person'",
            "party.legal_name_key = %s",
            "party.birth_date = %s OR party.birth_date IS NULL",
            "patient.name IS NULL",
            "party.name > %s",
            "ORDER BY party.name LIMIT %s FOR UPDATE",
        ):
            self.assertIn(fragment, query)
        db.commit.assert_not_called()

    def test_no_nonpatient_match_returns_an_empty_page(self):
        identity = patients.parse_identity({"single": "Synthetic Álex"}, "1992-02-29")
        db = Mock()
        db.sql.return_value = []
        with patch.dict("sys.modules", {"frappe": SimpleNamespace(db=db)}):
            self.assertEqual(patients.nonpatient_match_ids("synthetic-practice", identity, after=None, limit=25), [])
            for bad_limit in (0, patients.MAX_PAGE_SIZE + 1):
                with self.assertRaises(ValueError):
                    patients.nonpatient_match_ids("synthetic-practice", identity, after=None, limit=bad_limit)
        db.sql.assert_called_once()
        db.commit.assert_not_called()



if __name__ == "__main__":
    unittest.main()
