"""Cross-role Friday offers for synthetic requests left over from Wednesday."""
from datetime import timedelta
from unittest import TestCase
from unittest.mock import patch

from lab import ACTOR, CHOI, Lab, NOW, PRACTICE, groups
from views import document

OFFER_A4 = "offer-A4"
ACCEPT = "accept-"
OFFER_LABEL = "Offer Friday to A4"


class FridayTests(TestCase):
    def setUp(self):
        self.start("A4")

    def start(self, overflow, provider=None):
        self.lab = Lab()
        self.friday = self.lab.relief
        for step in ("login", "signin", "planner", "publication"):
            self.act(step)
        self.act("publish", departure=["office"], mode=["fixed"], travel=["normal"])
        self.switch("site-A")
        self.lab.schedule.add_to_rounds(ACTOR, "A", [groups.Need("A4", "checkup", 15, provider=provider)])
        self.act("submit", resident=["A5"])
        self.act("calendar")
        self.act("reserve", visit=[p for p in ("A1", "A2", "A3", "A4") if p != overflow])
        self.act("reserve", visit=[overflow, "A5"])
        self.staff()

    def act(self, action, **fields):
        self.lab.act(action, fields)

    def page(self):
        return document(self.lab, "test")

    def switch(self, role):
        self.act("accounts")
        self.act(role)

    def staff(self):
        self.switch("planner")
        self.act("publication")
        self.act("friday")

    def open_list(self):
        self.switch("site-A")
        self.act("calendar")

    def listings(self):
        return self.friday.portal.listings(self.lab.session, self.lab.selection)

    def offer(self):
        self.act("confirm")
        self.act(OFFER_A4)
        self.open_list()
        listing, = self.listings()
        return listing.token

    def test_confirmed_clinicians_do_not_override_provider_request(self):
        self.start("A4", CHOI)
        self.act("confirm")
        page = self.page()
        self.assertIn("No requests match the date and provider.", page)
        self.assertNotIn("Confirm an eligible provider", page)
        self.assertNotIn(OFFER_LABEL, page)

    def test_no_assignment_before_coverage_or_for_missing_duration(self):
        with self.assertRaises(PermissionError):
            self.act(OFFER_A4)
        self.assertIsNone(self.friday.book)
        self.act("confirm")
        options, requests = self.friday.comparison()
        self.assertEqual([o.segment.minutes for o in options], [50, 30])
        self.assertEqual(tuple(requests), ("A4",))
        self.assertIn(OFFER_LABEL, self.page())
        for person in ("A1", "A5", "B1"):
            with self.assertRaises(PermissionError):
                self.act("offer-" + person)
        self.assertIsNone(self.friday.book)

    def test_accept_moves_one_need_to_friday_and_preserves_wednesday(self):
        original = self.lab.wednesday.book.receipts
        token = self.offer()
        self.assertEqual(self.friday.book.remaining, 35)
        self.assertEqual(len(self.lab.requests("A")), 2)
        page = self.page()
        for private in ("Dr. Lee", "driving", self.friday.offers[0].reference):
            self.assertNotIn(private, page)
        self.act("prepare")
        self.act(ACCEPT + token)
        self.assertIn("Friday visit confirmed.", self.page())
        self.assertEqual(self.listings(), ())
        self.assertEqual(self.friday.book.remaining, 35)
        self.assertEqual([n.patient for n in self.lab.requests("A")], ["A5"])
        self.assertEqual(self.lab.wednesday.book.receipts, original)
        self.assertEqual(self.lab.wednesday.book.remaining, 0)
        self.assertEqual(self.lab.wednesday.existing()[-1].day, self.friday.day)
        self.assertIn("Fri Jan 08, 13:15", self.page())
        self.act("collect")
        self.assertIn("Saved list unavailable", self.page())
        with self.assertRaises(PermissionError):
            self.act("decline-" + token)
        self.act("back")
        self.assertIn("Booked · Fri Jan 08", self.page())
        self.act("series")
        self.act("preview", subject=["A4"], cadence=[self.lab.cadence])
        self.assertEqual(self.lab.occurrences()[2].status, "existing")
        self.staff()
        self.assertEqual(self.lab.wednesday.pending_counts(), (1, 0))

    def test_decline_releases_hold_and_old_decision_cannot_touch_replacement(self):
        token = self.offer()
        self.act("decline-" + token)
        self.assertEqual(self.friday.book.remaining, 50)
        self.assertEqual(len(self.lab.requests("A")), 2)
        self.staff()
        self.act(OFFER_A4)
        self.open_list()
        with self.assertRaises(PermissionError):
            self.act(ACCEPT + token)
        self.assertEqual([o.status for o in self.friday.offers], ["declined", "proposed"])
        self.assertEqual(self.friday.book.remaining, 35)

    def test_switch_and_revoke_both_prevent_acceptance(self):
        token = self.offer()
        self.switch("site-B")
        self.assertNotIn("Friday offers", self.page())
        with self.assertRaises(PermissionError):
            self.act(ACCEPT + token)
        self.open_list()
        with self.assertRaises(PermissionError):
            self.act(ACCEPT + token)
        current, = self.listings()
        self.lab.store.revoke(self.lab.access("facility").id)
        with self.assertRaises(PermissionError):
            self.act(ACCEPT + current.token)
        self.assertEqual(self.friday.accepted(), ())

    def test_changed_service_or_coverage_stops_the_decision(self):
        token = self.offer()
        self.friday.confirmed = False
        with self.assertRaises(PermissionError):
            self.act(ACCEPT + token)
        self.assertEqual(self.listings(), ())
        self.friday.confirmed = True
        listing, = self.listings()
        self.lab.roster.discharge("ends", self.lab.original_period("A", "A4"),
                                  at=NOW + timedelta(days=3))
        with self.assertRaises(PermissionError):
            self.act(ACCEPT + listing.token)
        self.assertEqual(self.friday.accepted(), ())

    def test_transfer_hides_the_proposed_visit_on_both_facility_calendars(self):
        token = self.offer()
        self.switch("planner")
        self.act("transfer")
        self.open_list()
        self.assertNotIn("Resident A4", self.page())
        self.assertEqual(self.listings(), ())
        with self.assertRaises(PermissionError):
            self.act(ACCEPT + token)
        self.switch("site-B")
        self.assertNotIn("Friday offers", self.page())
        self.check_held()

    def check_held(self, resident="A4"):
        self.staff()
        page = self.page()
        self.assertIn("Held for practice review", page)
        self.assertNotIn("Awaiting facility", page)
        self.assertNotIn(f"Resident {resident}", page)
        self.assertEqual(self.friday.book.remaining, 35)
        self.assertEqual(self.lab.wednesday.pending_counts(), (1, 1))

    def test_accepted_visit_after_transfer_needs_practice_review(self):
        token = self.offer()
        self.act(ACCEPT + token)
        self.switch("planner")
        self.act("transfer")
        self.check_held()
        self.assertEqual(self.friday.offers[0].status, "accepted")

    def test_thursday_discharge_does_not_make_friday_a_resolved_request(self):
        token = self.offer()
        self.act(ACCEPT + token)
        self.lab.roster.discharge("ends", self.lab.original_period("A", "A4"),
                                  at=NOW + timedelta(days=3))
        self.assertNotIn("Fri Jan 08", self.page())
        self.check_held()

    def test_changed_estimate_does_not_release_or_reoffer_a_hold(self):
        self.start("A1")
        self.act("confirm")
        self.act("offer-A1")
        self.switch("estimates")
        self.act("override")
        self.open_list()
        self.assertEqual(self.listings(), ())
        self.check_held("A1")
        self.assertNotIn("Offer Friday to A1", self.page())

    def test_recheck_staff_after_loading_history(self):
        self.offer()
        self.staff()
        history = self.friday.history

        def revoke_after_read():
            rows = history()
            self.lab.store.revoke(self.lab.access("staff").id)
            return rows

        with patch.object(self.friday, "history", revoke_after_read):
            with self.assertRaises(PermissionError):
                self.page()

    def test_no_offer_or_empty_book_if_staff_access_ends_before_the_segment(self):
        self.act("confirm")
        for end in (844, 845):
            staff = self.lab.access("staff")
            self.lab.store.revoke(staff.id)
            self.lab.store.add_login(ACTOR, PRACTICE, "staff", staff.subject, operations=staff.operations,
                                     evidence=f"staff-{end}", expires_at=self.friday._at(end))
            self.staff()
            if end == 844:
                self.assertNotIn(OFFER_LABEL, self.page())
                with self.assertRaises(PermissionError):
                    self.act(OFFER_A4)
                self.assertIsNone(self.friday.book)
        self.assertIn(OFFER_LABEL, self.page())
        self.act(OFFER_A4)
        self.assertEqual(self.friday.book.remaining, 35)

    def test_facility_grant_must_cover_the_entire_patient_segment(self):
        self.offer()
        for end in (815, 845):
            self.lab.store.revoke(self.lab.access("facility").id)
            self.lab.store.add_login(ACTOR, PRACTICE, "facility", "operator-A", site="A",
                                     evidence=f"change-{end}", operations={"roster", "schedule"},
                                     expires_at=self.friday._at(end))
            self.open_list()
            if end == 815:
                self.assertEqual(self.listings(), ())
                reference = self.friday.offers[0].reference
                with self.assertRaises(PermissionError):
                    self.friday.book.respond(ACTOR, reference, "accept")
        listing, = self.listings()
        self.act(ACCEPT + listing.token)
        self.assertEqual(len(self.friday.accepted()), 1)
