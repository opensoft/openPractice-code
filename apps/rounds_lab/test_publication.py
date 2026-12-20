"""Cross-role exercise with the same synthetic appointment and admissions."""
from datetime import timedelta
from unittest import TestCase
from unittest.mock import patch

from open_practice.patient_portal.roster import ServicePeriod

from lab import ACTOR, Lab, NOW, PRACTICE, groups
from views import document

MISSING_DURATION = "Visit duration needs review."


class PublishedRoundTests(TestCase):
    def setUp(self):
        self.lab = Lab()
        self.example = self.lab.wednesday
        self.act("login")
        self.act("signin")
        self.act("planner")
        self.act("publication")

    def act(self, action, **fields):
        self.lab.act(action, fields)

    def page(self):
        return document(self.lab, "preview")

    def setup_round(self, action="publish", origin="office", mode="fixed", travel="normal"):
        self.act(action, departure=[origin], mode=[mode], travel=[travel])

    def switch(self, destination):
        self.act("accounts")
        self.act(destination)

    def willow(self, extra=()):
        self.switch("site-A")
        if extra:
            self.act("submit", resident=list(extra))
        self.act("calendar")

    def test_capacity_needs_reviewed_travel_and_an_unchanged_preview(self):
        self.assertIn("45 min", self.page())
        self.setup_round("estimate", travel="missing")
        self.assertIn("Travel needs review", self.page())
        with self.assertRaises(PermissionError):
            self.setup_round(travel="missing")
        with self.assertRaises(ValueError):
            self.setup_round(travel="fallback")
        self.assertIsNone(self.example.book)
        self.setup_round("estimate", travel="fallback")
        self.assertIn("40 min", self.page())
        self.setup_round(travel="fallback")
        self.assertEqual(self.example.book.remaining, 40)
        with self.assertRaises(PermissionError):
            self.setup_round(travel="fallback")

    def test_withdrawal_invalidates_home_draft_and_keeps_route_details_private(self):
        with self.assertRaises(PermissionError):
            self.setup_round("estimate", origin="home")
        self.act("consent")
        self.setup_round("estimate", origin="home")
        self.assertIn("60 min", self.page())
        self.act("consent")
        with self.assertRaises(PermissionError):
            self.setup_round(origin="home")
        self.setup_round()
        self.willow()
        for term in ("home", "office", "drive", "Oak Terrace", "$"):
            self.assertNotIn(term, self.page())

    def test_five_needs_leave_overflow_and_unknown_duration_in_the_shared_queue(self):
        self.setup_round()
        self.willow(("A4", "A5"))
        self.act("reserve", visit=["A5", "A4", "A3", "A2", "A1"])
        page = self.page()
        self.assertIn("3 booked · 2 requested", page)
        self.assertIn("Additional capacity needs approval.", page)
        self.assertIn(MISSING_DURATION, page)
        self.assertEqual([v.resident for v in self.example.current()], ["A1", "A2", "A3"])
        self.assertEqual(self.example.book.remaining, 0)
        self.assertEqual([n.patient for n in self.lab.requests("A")], ["A4", "A5"])
        with self.assertRaises(ValueError):
            self.act("reserve", visit=["A4"])
        self.act("back")
        self.assertIn("2 requests", self.page())
        self.assertIn("Booked · Wed Jan 06", self.page())
        self.switch("planner")
        self.assertEqual([n.patient for n in self.lab.requests("A")], ["A4", "A5"])
        self.act("publication")
        self.assertIn("Extra requests</span><b>2", self.page())
        self.assertEqual(len(self.example.book.receipts), 5)

    def test_one_upcoming_discharge_does_not_block_other_residents(self):
        self.setup_round()
        self.willow()
        self.lab.roster.discharge("leaving", self.lab.original_period("A", "A1"), at=NOW + timedelta(days=1))
        self.assertIn("Window or service period needs review.", self.page())
        with self.assertRaises(ValueError):
            self.act("reserve", visit=["A1"])
        self.act("reserve", visit=["A2"])
        self.assertEqual(self.example.book.remaining, 30)

    def test_booking_preserves_an_unrelated_follow_up_and_excludes_the_same_occurrence(self):
        self.setup_round()
        self.willow()
        self.lab.schedule.add_to_rounds(ACTOR, "A", [groups.Need("A1", "follow-up", 25)])
        self.act("reserve", visit=["A1"])
        self.act("back")
        page = self.page()
        self.assertIn("25 min", page)
        self.assertIn("55 estimated minutes", page)
        self.act("series")
        self.assertEqual(self.lab.occurrences()[1].status, "existing")

    def test_past_window_does_not_consume_time(self):
        self.setup_round()
        self.willow()
        self.lab.now = NOW + timedelta(days=3)
        with self.assertRaises(ValueError):
            self.act("reserve", visit=["A2"])
        self.assertEqual(self.example.book.remaining, 45)

    def test_expiring_facility_grant_does_not_cover_the_round(self):
        self.setup_round()
        self.willow()
        self.lab.store.revoke(self.lab.access("facility").id)
        self.lab.store.add_login(ACTOR, PRACTICE, "facility", "operator-A", site="A",
                                 evidence="replacement", operations={"roster", "schedule"},
                                 expires_at=NOW + timedelta(days=1))
        self.willow()
        with self.assertRaises(ValueError):
            self.act("reserve", visit=["A2"])
        self.assertEqual(self.example.book.remaining, 45)

    def test_transfer_holds_the_booking_and_hides_it_from_both_facilities(self):
        self.act("consent")
        self.setup_round("estimate", "home", "flexible")
        self.setup_round("publish", "home", "flexible")
        self.willow(("A4",))
        self.act("reserve", visit=["A1", "A2", "A3", "A4"])
        self.assertEqual(len(self.example.current()), 4)
        self.act("prepare")
        self.switch("planner")
        self.act("transfer")
        self.act("publication")
        self.assertIn("Bookings held for review</span><b>1", self.page())
        self.willow()
        self.act("collect")
        self.assertIn("Saved list unavailable", self.page())
        self.assertNotIn("Resident A4", self.page())
        self.assertEqual(self.example.book.remaining, 0)
        self.switch("site-B")
        with self.assertRaises(PermissionError):
            self.act("calendar")
        self.assertNotIn("Booked ·", self.page())

    def test_transferred_overflow_is_held_and_no_longer_counts_as_active(self):
        self.setup_round()
        self.willow(("A4",))
        self.act("reserve", visit=["A1", "A2", "A3", "A4"])
        self.switch("planner")
        self.assertEqual(self.example.pending_counts(), (1, 0))
        self.act("transfer")
        self.act("publication")
        self.assertEqual(self.example.pending_counts(), (0, 1))
        self.assertIn("Extra requests</span><b>0", self.page())
        self.assertEqual(len(self.example.current()), 3)
        self.assertEqual(self.example.book.remaining, 0)

    def test_other_provider_is_held_before_a_mixed_selection_can_consume_time(self):
        self.setup_round()
        self.willow()
        restricted = groups.Need("A4", "checkup", 15, provider="Dr. Lee")
        self.lab.schedule.add_to_rounds(ACTOR, "A", [restricted])
        self.assertIn("Different provider required.", self.page())
        with self.assertRaises(ValueError):
            self.act("reserve", visit=["A1", "A4"])
        self.assertEqual(self.example.book.remaining, 45)

    def test_upcoming_discharge_moves_overflow_to_review(self):
        self.setup_round()
        self.willow(("A4",))
        self.act("reserve", visit=["A1", "A2", "A3", "A4"])
        self.lab.roster.discharge("end", self.lab.original_period("A", "A4"), at=NOW + timedelta(days=1))
        self.switch("planner")
        self.assertEqual(self.example.pending_counts(), (0, 1))

    def test_request_snapshot_does_not_survive_readmission_during_lookup(self):
        self.setup_round()
        self.willow()
        original = self.lab.requests

        def read(site):
            needs = original(site)
            self.lab.roster.discharge("end", self.lab.original_period("A", "A1"), at=NOW)
            self.lab.roster.admit("return", ServicePeriod(PRACTICE, "operator-A", "A", "A1", NOW))
            return needs

        with patch.object(self.lab, "requests", read):
            with self.assertRaises(ValueError):
                self.act("reserve", visit=["A1"])
        self.assertEqual(self.example.book.remaining, 45)
        self.assertEqual(self.example.book.receipts, ())

    def test_transfer_during_queue_read_drops_booking_on_this_response(self):
        self.setup_round()
        self.willow()
        self.act("reserve", visit=["A1"])
        original = self.lab.requests

        def read(site):
            needs = original(site)
            self.lab.roster.transfer("move", self.lab.original_period("A", "A1"), "operator-B", "B", at=NOW)
            return needs

        with patch.object(self.lab, "requests", read):
            self.assertNotIn("Resident A1", self.page())

    def test_readmission_during_roster_render_removes_old_request_and_minutes(self):
        self.setup_round()
        self.willow()
        self.act("back")
        read = self.example.calendar._read

        def during_read():
            yield from read()
            self.lab.roster.discharge("end", self.lab.original_period("A", "A1"), at=NOW)
            self.lab.roster.admit("return", ServicePeriod(PRACTICE, "operator-A", "A", "A1", NOW))

        with patch.object(self.example.calendar, "_read", during_read):
            page = self.page()
        self.assertIn("2 requests", page)
        self.assertIn("30 estimated minutes", page)
        self.assertIn('name="resident" value="A1"', page)

    def test_transfer_during_calendar_read_hides_selectable_and_pending_requests(self):
        self.setup_round()
        self.willow(("A5",))
        self.act("reserve", visit=["A1", "A5"])
        read = self.example.calendar._read

        def during_read():
            yield from read()
            for ref in ("A2", "A5"):
                self.lab.roster.transfer("move-" + ref, self.lab.original_period("A", ref),
                                         "operator-B", "B", at=NOW)

        with patch.object(self.example.calendar, "_read", during_read):
            page = self.page()
        self.assertNotIn("Resident A2", page)
        self.assertNotIn("Resident A5", page)
        self.assertIn("Resident A1", page)
        self.assertIn("Resident A3", page)

    def test_only_the_current_facility_grant_can_open_or_use_the_list(self):
        self.setup_round()
        self.willow()
        for refs in (["A1", "B1"], ["A1", "A1"], []):
            with self.assertRaises(ValueError):
                self.act("reserve", visit=refs)
        self.assertEqual(self.example.book.receipts, ())
        self.act("reserve", visit=["A1"])
        self.act("prepare")
        self.act("reserve", visit=["A2"])
        self.act("collect")
        self.assertIn("Saved list unavailable", self.page())
        self.act("prepare")
        self.lab.store.revoke(self.lab.access("facility").id)
        for action in ("collect", "reserve"):
            with self.assertRaises(PermissionError):
                self.act(action, visit=["A3"])
        with self.assertRaises(PermissionError):
            self.page()
        self.assertEqual(len(self.example.book.receipts), 2)

    def test_unpublished_capacity_and_revoked_publisher_cannot_book(self):
        self.lab.store.revoke(self.lab.access("staff").id)
        with self.assertRaises(PermissionError):
            self.setup_round()
        self.willow()
        self.assertIn("No published window", self.page())
        with self.assertRaises(ValueError):
            self.act("reserve", visit=["A1"])
        self.assertIsNone(self.example.book)

    def test_changed_estimate_needs_review_without_altering_the_original_request(self):
        self.setup_round()
        self.switch("estimates")
        self.act("offline")
        self.willow()
        self.act("reserve", visit=["A1"])
        self.assertIn(MISSING_DURATION, self.page())
        self.switch("estimates")
        self.act("override")
        self.willow()
        self.assertIn("Estimate changed.", self.page())
        self.assertNotIn(MISSING_DURATION, self.page())
        self.assertIsNone(self.example.book.receipts[0].need.minutes)
        self.assertEqual(self.example.book.remaining, 45)

    def test_reviewed_visit_minutes_are_charged_once(self):
        self.setup_round()
        self.switch("estimates")
        self.act("override")
        self.willow()
        self.act("reserve", visit=["A1"])
        self.assertEqual(self.example.book.remaining, 15)
        self.act("prepare")
        self.act("collect")
        self.assertIn("Visit list verified · 1 current", self.page())
