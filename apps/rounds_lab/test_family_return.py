"""Reopen only the latest authorized family group after changing roles."""
from datetime import timedelta
from unittest import TestCase
from unittest.mock import patch

from lab import Lab, PRACTICE
from open_practice.patient_portal.accounts import Member
from test_closeout import CONFIRM, NO_HOLD_CHANGE, ClosedMonday
from test_family_clinic import AFTERNOON, FAMILY, FIRST
from test_rebook import BOOK, OFFER
from test_round_follow_up import PENDING, REQUEST
from views import document

LATEST = "View latest booking"


class FamilyReturnTests(TestCase):
    def setUp(self):
        self.lab = Lab()
        for action in ("login", "signin", "add", "register"):
            self.lab.act(action, {"person": FAMILY})

    def act(self, action, **fields):
        self.lab.act(action, fields)

    def page(self):
        return document(self.lab, "sample")

    def family(self):
        self.act("accounts")
        self.act("family")

    def book(self, people):
        self.act("find", person=people)
        self.act(FIRST)

    def test_abandoned_search_keeps_last_confirmation_until_another_booking(self):
        self.act("review")
        self.family()
        self.assertNotIn(LATEST, self.page())
        self.book(["maya", "nia"])
        original = self.lab.visible_bookings()
        self.family()
        self.act("find", person=["eli"])
        self.act("change-search")
        self.act("latest")
        self.assertEqual(self.lab.visible_bookings(), original)
        self.act("prepare")
        self.assertIn("Nia Lane", self.page())
        self.family()
        self.book(["theo"])
        self.family()
        self.act("latest")
        self.assertEqual([v.patient for v in self.lab.visible_bookings()], ["theo"])
        self.assertNotIn("Nia Lane", self.page())

    def test_revocation_and_new_grant_cannot_reopen_an_old_confirmation(self):
        self.act("review")
        self.family()
        self.book(["nia"])
        self.family()
        self.assertIn(LATEST, self.page())
        grant, = self.lab.preview
        self.lab.store.revoke(grant.id)
        receipt, = self.lab.session.register_family(PRACTICE, "again", [Member("nia", "dependent")])
        self.lab.store.approve_patient(receipt, "nia", evidence="new", operations={"schedule"})
        self.act("find", person=["nia"])
        self.act("change-search")
        self.assertNotIn(LATEST, self.page())
        with self.assertRaises(PermissionError):
            self.act("latest")

    def test_revocation_during_calendar_lookup_withholds_the_stale_form(self):
        self.act("review")
        self.family()
        self.book(["nia", "eli"])
        self.family()
        nia = next(g for g in self.lab.preview if g.subject == "nia")
        read = self.lab.schedule.current_appointment

        def withdraw(actor, reference):
            visit = read(actor, reference)
            if visit.patient == "eli":
                self.lab.store.revoke(nia.id)
            return visit

        with patch.object(self.lab.schedule, "current_appointment", withdraw), self.assertRaises(PermissionError):
            self.page()
        self.assertNotIn("Nia Lane", self.page())
        self.act("latest")
        self.assertEqual([v.patient for v in self.lab.visible_bookings()], ["eli"])

    def test_expired_and_cancelled_visits_drop_out_individually(self):
        for person, receipt in self.lab.pending.items():
            expiry = self.lab.now + timedelta(minutes=1) if person == "nia" else None
            self.lab.store.approve_patient(receipt, person, evidence=person, operations={"schedule"},
                                           expires_at=expiry)
        self.family()
        self.book(FAMILY)
        self.lab.now += timedelta(minutes=1)
        self.lab.schedule.cancel(self.lab.actor, self.lab.booked[2].reference)
        self.family()
        self.act("latest")
        self.assertEqual([v.patient for v in self.lab.visible_bookings()], ["maya", "theo"])
        self.assertNotIn("Nia Lane", self.page())
        self.assertNotIn("Eli Lane", self.page())
        self.act("logout")
        self.act("login")
        self.act("signin")
        self.assertFalse(self.lab.booked)
        self.assertFalse(self.lab.booking_grants)


class FamilyAndRoundsTests(ClosedMonday, TestCase):
    def test_reopen_after_closeout_follow_up_and_rebooking(self):
        self.switch("add")
        self.lab.act("register", {"person": FAMILY})
        self.act("review")
        self.act("family")
        self.lab.act("find", {"person": FAMILY, **AFTERNOON})
        self.act(FIRST)
        visits = self.lab.visible_bookings()
        self.assertEqual(len({v.reference for v in visits}), 4)
        self.assertEqual((visits[0].start, visits[-1].end), (720, 810))

        self.calendar()
        self.missed_visit()
        self.review()
        self.click(CONFIRM)
        self.click(REQUEST)
        self.facility_board()
        self.assertNotIn("Maya Lane", self.page())
        self.click(OFFER)
        self.click(BOOK)
        self.staff_board()
        self.assertIn(PENDING, self.page())
        self.assertIn(NO_HOLD_CHANGE, self.page())

        self.switch("family")
        self.click(LATEST)
        self.assertEqual(self.lab.visible_bookings(), visits)
        self.assertNotIn("Willow Court", self.page())
        self.assertNotIn(PENDING, self.page())
        self.assertEqual(self.book.bookings[:-1], self.booked)
        self.assertEqual(self.book.bookings[-1].need.patient, "A1")
