from datetime import datetime, timedelta, timezone
from unittest import TestCase
from uuid import UUID

from open_practice.patient_portal.calendar import render_appointment_calendar


class AppointmentCalendarTests(TestCase):
    def setUp(self):
        self.event = {
            "calendar_uid": UUID("afd326d9-b4ce-4f31-aa1c-dc5db7cf1261"),
            "starts_at": datetime(2026, 11, 1, 7, 30, tzinfo=timezone.utc),
            "ends_at": datetime(2026, 11, 1, 8, 0, tzinfo=timezone.utc),
            "time_zone": "America/Denver",
            "location": "North Clinic, Suite 2",
            "issued_at": datetime(2026, 10, 15, 12, tzinfo=timezone.utc),
        }

    def render(self, **changes):
        return render_appointment_calendar(**{**self.event, **changes})

    def test_neutral_event_preserves_time_zone_and_exact_instant(self):
        document = self.render().decode("utf-8")
        lines = document.split("\r\n")
        self.assertIn("BEGIN:VCALENDAR", lines)
        self.assertIn("VERSION:2.0", lines)
        self.assertIn("BEGIN:VEVENT", lines)
        self.assertIn("SUMMARY:Appointment", lines)
        self.assertIn("DTSTART:20261101T073000Z", lines)
        self.assertIn("DTEND:20261101T080000Z", lines)
        self.assertIn("DTSTAMP:20261015T120000Z", lines)
        self.assertIn("DESCRIPTION:Appointment time 2026-11-01 01:30 (America/Denver)", lines)
        self.assertIn(r"LOCATION:North Clinic\, Suite 2", lines)
        self.assertIn("UID:afd326d9-b4ce-4f31-aa1c-dc5db7cf1261", lines)
        self.assertTrue(document.endswith("END:VCALENDAR\r\n"))
        self.assertEqual(document.count("BEGIN:VEVENT"), 1)
        self.assertNotRegex(document, r"(?i)(attendee:|organizer:|url:|https?://)")

    def test_repeated_wall_clock_time_has_two_distinct_utc_instants(self):
        later = self.render(
            starts_at=self.event["starts_at"] + timedelta(hours=1),
            ends_at=None,
        ).decode()
        self.assertIn("DTSTART:20261101T083000Z", later)
        self.assertIn("Appointment time 2026-11-01 01:30 (America/Denver)", later)
        self.assertNotIn("DTEND", later)

    def test_long_unicode_location_folds_cleanly_and_escapes_text(self):
        location = "Clínica Norte, Suite 2; " + "ó" * 60
        artifact = self.render(location=location)
        for line in artifact.split(b"\r\n"):
            self.assertLessEqual(len(line), 75)
            line.decode("utf-8")
        unfolded = artifact.replace(b"\r\n ", b"").decode()
        self.assertIn("LOCATION:Clínica Norte\\, Suite 2\\; " + "ó" * 60, unfolded)

    def test_no_location_and_same_uid_on_repeat(self):
        first = self.render(location=None).decode()
        second = self.render(
            location=None, issued_at=datetime(2026, 10, 15, 13, tzinfo=timezone.utc),
        ).decode()
        self.assertNotIn("LOCATION:", first)
        uid = "UID:afd326d9-b4ce-4f31-aa1c-dc5db7cf1261"
        self.assertIn(uid, first)
        self.assertIn(uid, second)

    def test_public_site_label_can_contain_punctuation(self):
        artifact = self.render(location="Clinic: North / Suite #2").decode("utf-8")
        self.assertIn("LOCATION:Clinic: North / Suite #2\r\n", artifact)

    def test_relative_and_nonstandard_location_links_are_refused(self):
        for location in (
            "/visit/synthetic-appointment",
            " //portal.example.test/visit/synthetic-appointment",
            "../visit/synthetic-appointment",
            "?appointment=synthetic-appointment",
            "https:portal.example.test/visit/synthetic-appointment",
        ):
            with self.subTest(location=location), self.assertRaisesRegex(ValueError, "public site label"):
                self.render(location=location)

    def test_invalid_schedule_or_private_location_is_refused(self):
        for changes in (
            {"starts_at": datetime(2026, 11, 1, 1, 30)},
            {"time_zone": "../invalid"},
            {"ends_at": self.event["starts_at"]},
            {"calendar_uid": UUID("afd326d9-b4ce-1f31-aa1c-dc5db7cf1261")},
            {"location": "https://portal.example.test/private"},
            {"location": "room\r\nURL:https://portal.example.test/private"},
            {"location": "guest@example.test"},
        ):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                self.render(**changes)
