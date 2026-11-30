"""Dated contact timelines and closed registry inputs."""
from copy import deepcopy
from unittest import TestCase
from unittest.mock import patch

from open_practice.registry import contacts
from open_practice.registry.transport import ApiFault


PATIENT = {"practice_id": "synthetic-practice", "patient_id": "synthetic-patient"}
FIRST_PHONE = {"use": "mobile", "number": "+15550100001", "preferred": True}
SECOND_PHONE = {"use": "mobile", "number": "+15550100002", "preferred": True}
FIRST_ADDRESS = {
    "use": "home", "lines": ["1 Synthetic Avenue"], "city": "Synthetic",
    "country": "US", "preferred": True,
}


class ContactTimelineTest(TestCase):
    def setUp(self):
        self.rows = []
        read_patch = patch.object(contacts, "_load", side_effect=lambda patient: deepcopy(self.rows))
        write_patch = patch.object(
            contacts, "_append", side_effect=lambda patient, row: self.rows.append(deepcopy(row))
        )
        self.addCleanup(read_patch.stop)
        self.addCleanup(write_patch.stop)
        read_patch.start()
        write_patch.start()

    def change(self, fact_kind, action, day, **options):
        return contacts.change(PATIENT, fact_kind=fact_kind, action=action, effective_on=day, **options)

    def view(self, day, *, include_history=False):
        return contacts.project(PATIENT, as_of=day, include_history=include_history)

    def test_revised_postal_address_keeps_the_original_version_and_dates(self):
        original = self.change("postal_address", "create", "2026-02-01", values=FIRST_ADDRESS)["result"]
        revised_values = {**FIRST_ADDRESS, "lines": ["2 Synthetic Avenue"]}
        revised = self.change(
            "postal_address", "revise", "2026-03-01", fact_id=original["fact_id"], values=revised_values,
        )
        self.assertEqual(revised["before"], [original])
        self.assertEqual(revised["result"]["fact_id"], original["fact_id"])
        self.assertNotEqual(revised["result"]["version_id"], original["version_id"])
        previous = self.view("2026-02-28", include_history=True)
        self.assertEqual(previous["postal_addresses"][0]["values"], FIRST_ADDRESS)
        self.assertEqual(previous["postal_addresses"][0]["effective_through"], "2026-02-28")
        self.assertEqual(previous["history"][0]["version_id"], original["version_id"])
        self.assertEqual(self.view("2026-03-01")["postal_addresses"][0]["values"], revised_values)
        self.assertIsNone(self.rows[0]["effective_through"])
        self.assertEqual(self.rows[0]["values"], FIRST_ADDRESS)

    def test_second_preferred_phone_splits_the_first_and_audits_both(self):
        first = self.change("phone", "create", "2026-01-01", values=FIRST_PHONE)["result"]
        second = self.change("phone", "create", "2026-02-01", values=SECOND_PHONE)
        self.assertEqual(second["before"], [first])
        self.assertEqual({item["values"]["preferred"] for item in second["after"]}, {True, False})
        self.assertEqual(self.view("2026-01-31")["phones"][0]["values"], FIRST_PHONE)
        preferred = [row for row in self.view("2026-02-01")["phones"] if row["values"]["preferred"]]
        self.assertEqual([row["values"] for row in preferred], [SECOND_PHONE])
        self.assertEqual(len(self.rows), 3)

    def test_contact_deactivation_and_reactivation_leave_dated_history(self):
        values = {"address": "synthetic@example.invalid"}
        created = self.change("email", "create", "2026-01-01", values=values)["result"]
        ended = self.change("email", "deactivate", "2026-01-04", fact_id=created["fact_id"])
        self.assertFalse(ended["result"]["active"])
        self.assertEqual(self.view("2026-01-03")["emails"][0]["values"], values)
        self.assertEqual(self.view("2026-01-04")["emails"], [])
        self.change("email", "reactivate", "2026-01-06", fact_id=created["fact_id"])
        self.assertEqual(self.view("2026-01-05")["emails"], [])
        self.assertEqual(self.view("2026-01-06")["emails"][0]["values"], values)
        self.assertEqual(len(self.view("2026-01-06", include_history=True)["history"]), 3)

    def test_same_day_correction_preserves_the_superseded_version(self):
        first = self.change("phone", "create", "2026-01-01", values=FIRST_PHONE)["result"]
        self.change("phone", "revise", "2026-01-01", fact_id=first["fact_id"], values=SECOND_PHONE)
        projected = self.view("2026-01-01", include_history=True)
        self.assertEqual([row["values"] for row in projected["phones"]], [SECOND_PHONE])
        superseded = [row for row in projected["history"] if row.get("superseded")]
        self.assertEqual([row["version_id"] for row in superseded], [first["version_id"]])

    def test_planned_preference_conflict_refuses_without_writes(self):
        self.change("phone", "create", "2026-02-01", values=FIRST_PHONE)
        with self.assertRaises(ApiFault) as rejected:
            self.change("phone", "create", "2026-01-01", values=SECOND_PHONE)
        self.assertEqual((rejected.exception.status, rejected.exception.code), (409, "action_held"))
        self.assertEqual(len(self.rows), 1)

    def test_inclusive_expiry_and_closed_field_validation(self):
        self.change(
            "email", "create", "2026-01-01", effective_through="2026-01-02",
            values={"address": "synthetic@example.invalid"},
        )
        self.assertEqual(len(self.view("2026-01-02")["emails"]), 1)
        self.assertEqual(self.view("2026-01-03")["emails"], [])
        for invalid in ({**FIRST_PHONE, "medical_notes": "rejected"}, {**FIRST_PHONE, "preferred": 1}):
            with self.assertRaises(ApiFault) as rejected:
                self.change("phone", "create", "2026-01-01", values=invalid)
            self.assertEqual(rejected.exception.code, "invalid_request")
        self.assertEqual(len(self.rows), 1)
