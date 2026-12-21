"""Family visit preferences, protected rounds and final availability checks."""
from dataclasses import replace
from unittest import TestCase
from unittest.mock import patch

from family_example import RIVERA
from lab import DAY, LEE, NEXT_DAY, PRACTICE, Lab
from open_practice.patient_portal.accounts import Member
from views import document

FAMILY = ["maya", "nia", "eli", "theo"]
FIRST = "book-0"
REVISE = "change-search"
AFTERNOON = {"date": ["next"], "provider": ["lee"], "time": ["afternoon"]}
EXTEND_NIA = {"visit-nia": ["extended"]}


class FamilyClinicTests(TestCase):
    def setUp(self):
        self.lab = Lab()
        for action in ("login", "signin", "add", "register", "review", "family"):
            self.lab.act(action, {"person": FAMILY})

    def find(self, people=None, **prefs):
        self.lab.act("find", {"person": people or FAMILY, **prefs})

    def page(self):
        return document(self.lab, "sample")

    def test_move_one_child_first_and_book_her_own_visit_type(self):
        self.find(first=["nia"], **AFTERNOON, **EXTEND_NIA)
        page = self.page()
        for text in ("100 min together", "1. Nia Lane", "2. Maya Lane", "Extended · 30 min",
                     "Dr. Lee · Monday, January 11", "12:00 PM – 1:40 PM"):
            self.assertIn(text, page)
        self.lab.act(FIRST, {})
        visits = self.lab.visible_bookings()
        self.assertEqual([(v.patient, v.start, v.end) for v in visits],
                         [("nia", 720, 750), ("maya", 750, 780), ("eli", 780, 800), ("theo", 800, 820)])
        self.assertEqual({(v.provider, v.day) for v in visits}, {(LEE, NEXT_DAY)})
        self.assertEqual(len({v.reference for v in visits}), 4)
        self.assertEqual(len({v.group for v in visits}), 1)
        self.assertNotIn(RIVERA, self.page())
        with self.assertRaises(PermissionError):
            self.lab.act(FIRST, {})

    def test_full_trip_prevents_morning_offer_without_exposing_facility(self):
        self.find(["eli", "theo"], date=["next"], provider=["lee"], time=["morning"], first=["theo"])
        self.assertFalse(self.lab.options)
        page = self.page()
        self.assertIn("No complete block", page)
        for text in ("Willow Court", "Dr. Lee", "A1", "Travel", FIRST):
            self.assertNotIn(text, page)
        self.lab.act(REVISE, {})
        prefs = self.page()
        self.assertIn('value="theo" selected', prefs)
        self.assertEqual(prefs.count(" checked>"), 2)
        self.find(["eli", "theo"], **AFTERNOON)
        self.assertEqual(self.lab.options[0].start, 720)
        self.assertFalse(self.lab.booked)

    def test_any_eligible_provider_and_both_dates_are_explicit(self):
        self.find(date=["either"], provider=["any"], time=["morning"])
        options = self.lab.options
        self.assertEqual({(b.day, b.provider) for b in options},
                         {(DAY, LEE), (DAY, RIVERA), (NEXT_DAY, RIVERA)})
        self.assertTrue(all(b.end <= 720 for b in options))
        page = self.page()
        self.assertIn("9:00 AM – 10:30 AM · Dr. Rivera · Jan 11", page)
        self.assertNotIn("Willow Court", page)
        index = next(i for i, block in enumerate(options) if block.day == NEXT_DAY)
        self.lab.act(f"book-{index}", {})
        self.assertEqual({(v.day, v.provider) for v in self.lab.booked}, {(NEXT_DAY, RIVERA)})

    def test_extended_visit_requires_room_and_move_keeps_clinician(self):
        self.find(["nia"], provider=["lee"], time=["morning"], **EXTEND_NIA)
        self.assertFalse(self.lab.options)
        self.lab.act(REVISE, {})
        self.find(["nia"], provider=["lee"], time=["afternoon"], **EXTEND_NIA)
        self.lab.act(FIRST, {})
        original, = self.lab.booked
        self.lab.act("move", {"person": ["nia"]})
        self.assertTrue(all(b.provider == LEE and b.start >= 720 for b in self.lab.options))
        self.lab.act(FIRST, {})
        moved, = self.lab.booked
        self.assertEqual(moved, replace(original, day=NEXT_DAY, revision=1))

    def test_new_rounds_block_rejects_entire_group_then_allows_fresh_search(self):
        self.find(**AFTERNOON)
        trip, = self.lab.standing.reserved(only=NEXT_DAY)
        extended = replace(trip.candidate.block, minutes=210)
        changed = replace(trip, candidate=replace(trip.candidate, block=extended))
        with patch.object(self.lab.standing, "reserved", return_value=(changed,)):
            with self.assertRaises(ValueError):
                self.lab.act(FIRST, {})
            self.assertFalse(self.lab.booked)
            self.assertEqual(self.lab.page, "family")
            self.find(**AFTERNOON)
            self.assertEqual(self.lab.options[0].start, 750)
        self.lab.act(REVISE, {})
        self.find(**AFTERNOON)
        self.assertEqual(self.lab.options[0].start, 720)

    def test_leave_during_rounds_lookup_prevents_booking_any_family_member(self):
        self.find(**AFTERNOON)
        reserved = self.lab.standing.reserved

        def withdraw():
            self.lab.standing.leave.add((LEE, NEXT_DAY))
            return reserved()

        with patch.object(self.lab.standing, "reserved", withdraw), self.assertRaises(ValueError):
            self.lab.act(FIRST, {})
        self.assertFalse(self.lab.booked)
        self.assertEqual(self.lab.page, "family")
        self.assertFalse(self.lab.options)

    def test_unavailable_move_returns_to_confirmed_originals(self):
        self.find(provider=["lee"])
        self.lab.act(FIRST, {})
        before = self.lab.visible_bookings()
        self.lab.act("move", {"person": ["nia"]})
        self.assertTrue(self.lab.options)
        self.lab.standing.leave.add((LEE, NEXT_DAY))
        with self.assertRaises(ValueError):
            self.lab.act(FIRST, {})
        self.assertEqual(self.lab.visible_bookings(), before)
        self.assertIn("No replacement block fits", self.page())
        self.assertNotIn(FIRST, self.page())
        self.assertFalse(self.lab.options)

    def test_regrant_during_final_calendar_lookup_requires_new_search(self):
        self.find()
        original = next(g for g in self.lab.preview if g.subject == "theo")
        reserved = self.lab.standing.reserved

        def regrant():
            self.lab.store.revoke(original.id)
            receipt, = self.lab.session.register_family(PRACTICE, "retry", [Member("theo", "dependent")])
            self.lab.store.approve_patient(receipt, "theo", evidence="fresh", operations={"schedule"})
            return reserved()

        with patch.object(self.lab.standing, "reserved", regrant), self.assertRaises(PermissionError):
            self.lab.act(FIRST, {})
        self.assertFalse(self.lab.booked)
        with self.assertRaises(PermissionError):
            self.page()

    def test_removing_the_first_child_does_not_reselect_them_when_correcting_order(self):
        self.find(["nia", "eli"], first=["nia"], **AFTERNOON)
        self.lab.act(REVISE, {})
        with self.assertRaises(ValueError):
            self.find(["eli"], first=["nia"], **AFTERNOON)
        page = self.page()
        self.assertIn("Choose someone you checked", page)
        self.assertIn('value="listed" selected', page)
        self.assertIn('value="lee" selected', page)
        self.assertEqual(page.count(" checked>"), 1)
        self.assertIn('aria-label="Eli Lane" checked', page)
        self.find(["eli"], **AFTERNOON)
        self.assertEqual([v.patient for v in self.lab.options[0].visits], ["eli"])

    def test_revocation_during_readiness_lookup_withholds_stale_confirmation(self):
        self.find(first=["nia"], provider=["lee"])
        self.lab.act(FIRST, {})
        original = next(g for g in self.lab.preview if g.subject == "nia")
        status = self.lab.prep.status

        def withdraw(visit):
            if visit.patient == "eli":
                self.lab.store.revoke(original.id)
            return status(visit)

        with patch.object(self.lab.prep, "status", withdraw), self.assertRaises(PermissionError):
            self.page()
        self.assertNotIn("Nia Lane", self.page())

    def test_preferences_must_be_listed_once_and_first_must_be_selected(self):
        for prefs in ({"first": ["maya"]}, {"time": ["night"]}, {"provider": ["lee", "any"]},
                      {"date": ["other"]}, {"visit-eli": ["unknown"]}):
            with self.subTest(prefs=prefs), self.assertRaises(ValueError):
                self.find(["eli"], **prefs)
        self.assertFalse(self.lab.options)
        self.assertFalse(self.lab.booked)
