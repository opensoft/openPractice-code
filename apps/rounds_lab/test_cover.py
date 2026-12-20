"""Cross-role tests for a single standing round after a provider callout."""
import re
from datetime import timedelta
from unittest import TestCase
from unittest.mock import patch

from open_practice.group_scheduling import Need, Segment
from open_practice.recurring_rounds import Occurrence

from cover_example import CHOI, TEAM, WINDOWS
from lab import Lab, NEXT_DAY, NOW, PRACTICE
from views import document

KIM = "Dr. Kim"
OFFER_KIM = "Offer Dr. Kim"
LEE = "Dr. Lee"
CHOOSE_KIM = "substitute-" + KIM
CHOOSE_CHOI = "substitute-Dr. Choi"
ACCEPT = "cover-accept-"
DECLINE = "cover-decline-"
REPLACEMENT = "Replacement provider"
UNAVAILABLE = "Saved list unavailable"
WILLOW = "site-A"
DESTINATION = "operator-B"
FIRST = "Mon Jan 11, 09:30"
FIRST_KIM = FIRST + " – 09:45 · Dr. Kim"
RESIDENT = "Resident A4"


class CoverTests(TestCase):
    def setUp(self):
        self.lab = Lab()
        self.cover = self.lab.standing.cover
        for step in ("login", "signin", "planner", "standing", "publish-series"):
            self.act(step)
        self.book = self.lab.standing.book
        for resident in ("A1", "A4"):
            self.switch(WILLOW)
            self.act("series")
            self.act("review-series", subject=[resident], cadence=[self.lab.cadence])
            self.act("book-series")
        self.initial = self.book.bookings
        self.remaining = self.book.remaining

    def act(self, action, **fields):
        self.lab.act(action, fields)

    def switch(self, account):
        self.act("accounts")
        self.act(account)

    def page(self):
        return document(self.lab, "test")

    def staff(self):
        self.switch("planner")
        self.act("standing")

    def calendar(self):
        self.switch(WILLOW)
        self.act("calendar")

    def offer(self):
        self.staff()
        self.act("callout")
        self.act(CHOOSE_KIM)
        self.calendar()
        return self.token()

    def token(self):
        page = self.page()
        self.assertIn(REPLACEMENT, page)
        return re.search(r'value="cover-accept-([a-z0-9]+)"', page)[1]

    def assert_reserved(self):
        self.assertEqual(self.book.bookings, self.initial)
        self.assertEqual(self.book.remaining, self.remaining)

    def split_offer(self):
        self.staff()
        self.act("callout")
        self.act(WINDOWS)
        self.act(TEAM)
        self.calendar()
        return self.token()

    def test_one_handoff_only_when_no_single_substitute_fits(self):
        self.staff()
        self.act("callout")
        with self.assertRaises(PermissionError):
            self.act(TEAM)
        self.act(WINDOWS)
        page = self.page()
        self.assertIn("75 min driving in total", page)
        self.assertNotIn(OFFER_KIM, page)
        with self.assertRaises(PermissionError):
            self.act(CHOOSE_KIM)
        self.act(TEAM)
        self.assertIn("Dr. Kim and Dr. Choi", self.page())
        with self.assertRaises(PermissionError):
            self.act(WINDOWS)
        self.calendar()
        self.assertEqual(len(self.lab.wednesday.existing()), 6)
        page = self.page()
        self.assertIn("09:30 – 09:45 · Dr. Kim", page)
        self.assertIn("09:45 – 10:00 · Dr. Choi", page)
        for private in ("driving", "Patel", "north", "west", "window"):
            self.assertNotIn(private, page)
        self.act(ACCEPT + self.token())
        visits = self.lab.wednesday.existing()
        self.assertEqual([v.provider for v in visits], [KIM, CHOI] + [LEE] * 6)
        self.assertEqual(len(self.cover.book.history), 1)
        self.assert_reserved()
        self.staff()
        with self.assertRaises(PermissionError):
            self.act(WINDOWS)
        self.assertIn("Confirmed visits</span><b>8", self.page())

    def test_declining_both_allows_new_single_offer_but_invalidates_team_token(self):
        token = self.split_offer()
        self.act(DECLINE + token)
        self.assertNotIn(FIRST, self.page())
        self.staff()
        self.act(WINDOWS)
        self.act(CHOOSE_CHOI)
        self.calendar()
        current = self.token()
        with self.assertRaises(PermissionError):
            self.act(ACCEPT + token)
        self.act(ACCEPT + current)
        self.assertEqual([v.provider for v in self.cover.replacements()], [CHOI, CHOI])
        self.assert_reserved()

    def test_new_booking_before_second_callout_invalidates_old_handoff(self):
        token = self.split_offer()
        self.lab.standing.leave.remove((LEE, NEXT_DAY))
        self.act("back")
        self.act("series")
        self.act("review-series", subject=["A2"], cadence=[self.lab.cadence])
        self.act("book-series")
        self.assertEqual(len(self.cover.originals()), 3)
        self.staff()
        self.act("callout")
        self.assertIn("Visits held for practice review.", self.page())
        self.calendar()
        self.assertNotIn(REPLACEMENT, self.page())
        with self.assertRaises(PermissionError):
            self.act(ACCEPT + token)
        self.assertFalse(self.cover.replacements())

    def test_unrelated_new_availability_does_not_displace_a_reviewed_team(self):
        token = self.split_offer()
        self.cover.busy = ()
        self.act(ACCEPT + token)
        self.assertEqual([v.provider for v in self.cover.replacements()], [KIM, CHOI])
        self.assertIn(FIRST_KIM, self.page())
        self.lab.standing.leave.add((CHOI, NEXT_DAY))
        self.assertNotIn(FIRST, self.page())
        self.assert_reserved()

    def test_first_clinician_leave_during_second_trip_check_invalidates_prepared_list(self):
        token = self.split_offer()
        self.act(ACCEPT + token)
        self.act("prepare")
        compare = self.cover._options

        def change(reservations, provider):
            if reservations[0].need.patient == "A4":
                self.lab.standing.leave.add((KIM, NEXT_DAY))
            return compare(reservations, provider)

        with patch.object(self.cover, "_options", change):
            self.act("collect")
        self.assertIn(UNAVAILABLE, self.page())
        self.assertEqual(len(self.lab.wednesday.existing()), 6)
        self.assert_reserved()

    def test_second_clinician_cannot_drive_after_a_new_commitment(self):
        token = self.split_offer()
        self.cover.busy += (Segment(NEXT_DAY, CHOI, 15, confirmed=True, start=555),)
        with self.assertRaises(PermissionError):
            self.act(ACCEPT + token)
        self.assertNotIn(REPLACEMENT, self.page())
        self.assertNotIn(FIRST, self.page())
        self.assertEqual(self.cover.book.current.status, "proposed")
        self.assert_reserved()

    def test_transfer_of_second_resident_prevents_approval_of_first_visit(self):
        token = self.split_offer()
        self.lab.roster.transfer("move", self.lab.original_period("A", "A4"), DESTINATION, "B", at=NOW)
        with self.assertRaises(PermissionError):
            self.act(ACCEPT + token)
        self.assertNotIn(RESIDENT, self.page())
        self.assertNotIn(FIRST, self.page())
        self.assert_reserved()

    def test_rank_full_trips_and_reconfirm_only_the_affected_date(self):
        self.act("prepare")
        self.staff()
        with self.assertRaises(PermissionError):
            self.act(CHOOSE_KIM)
        self.act("callout")
        page = self.page()
        self.assertLess(page.index(OFFER_KIM), page.index("Offer Dr. Choi"))
        self.assertIn("30 min driving", page)
        self.assertNotIn("Offer Dr. Patel", page)
        self.assertIn("Held for review</span><b>2", page)
        with self.assertRaises(PermissionError):
            self.act("substitute-Dr. Patel")
        self.act(CHOOSE_KIM)
        self.assertIn("Awaiting Willow Court", self.page())
        self.calendar()
        self.act("collect")
        self.assertIn(UNAVAILABLE, self.page())
        self.assertEqual(len(self.lab.wednesday.existing()), 6)
        self.act("prepare")
        page = self.page()
        proposal = self.cover.book.current
        for private in ("driving", "Patel", "Choi", "on leave", proposal.reference, proposal.proposed_by):
            self.assertNotIn(private, page)
        self.assertIn("09:45 – 10:00", page)
        self.act(ACCEPT + self.token())
        self.assertIn(FIRST_KIM, self.page())
        self.assertNotIn(REPLACEMENT, self.page())
        visits = self.lab.wednesday.existing()
        self.assertEqual(len(visits), 8)
        self.assertEqual([v.provider for v in visits], [KIM, KIM] + [LEE] * 6)
        decision = self.cover.book.current
        self.assertNotEqual(decision.proposed_by, decision.decided_by)
        self.act("collect")
        self.assertIn(UNAVAILABLE, self.page())
        self.assert_reserved()
        self.act("back")
        self.act("series")
        self.assertEqual(self.lab.occurrences()[0].status, "existing")
        self.staff()
        self.assertIn("Confirmed visits</span><b>8", self.page())

    def test_decline_keeps_holds_and_old_approval_cannot_decide_fresh_proposal(self):
        token = self.offer()
        self.act(DECLINE + token)
        self.assertNotIn(FIRST, self.page())
        self.staff()
        self.act(CHOOSE_CHOI)
        self.calendar()
        current = self.token()
        with self.assertRaises(PermissionError):
            self.act(ACCEPT + token)
        self.act(ACCEPT + current)
        self.assertIn(FIRST + " – 09:45 · Dr. Choi", self.page())
        self.assertEqual([v.status for v in self.cover.book.history], ["declined", "accepted"])
        self.assert_reserved()

    def test_switch_and_revoke_invalidate_review(self):
        token = self.offer()
        self.switch("site-B")
        self.assertNotIn(REPLACEMENT, self.page())
        with self.assertRaises(PermissionError):
            self.cover.respond(ACCEPT + token)
        self.calendar()
        with self.assertRaises(PermissionError):
            self.act(ACCEPT + token)
        token = self.token()
        self.lab.store.revoke(self.lab.access("facility").id)
        with self.assertRaises(PermissionError):
            self.act(ACCEPT + token)
        self.assertEqual(self.cover.book.current.status, "proposed")

    def test_transfer_blocks_partial_replacement(self):
        token = self.offer()
        self.lab.roster.transfer("move", self.lab.original_period("A", "A4"), DESTINATION, "B", at=NOW)
        with self.assertRaises(PermissionError):
            self.act(ACCEPT + token)
        self.assertNotIn(REPLACEMENT, self.page())
        self.assertNotIn(RESIDENT, self.page())
        self.assert_reserved()

    def test_expiry_during_last_appointment_prevents_a_partial_offer(self):
        self.offer()
        grant = self.lab.access("facility")
        self.lab.store.revoke(grant.id)
        self.lab.store.add_login(self.lab.actor, PRACTICE, "facility", grant.subject,
                                 site=grant.site, operations=grant.operations, evidence="short",
                                 expires_at=NOW + timedelta(days=7, hours=1, minutes=59))
        self.calendar()
        self.assertNotIn(REPLACEMENT, self.page())
        self.assert_reserved()

    def test_substitute_goes_on_leave_before_decision(self):
        token = self.offer()
        self.lab.standing.leave.add((KIM, NEXT_DAY))
        with self.assertRaises(PermissionError):
            self.act(ACCEPT + token)
        self.assertNotIn(REPLACEMENT, self.page())
        self.staff()
        self.assertNotIn("Awaiting Willow Court", self.page())
        self.assert_reserved()

    def test_transfer_after_acceptance_hides_only_the_old_admission(self):
        token = self.offer()
        self.act(ACCEPT + token)
        self.switch("planner")
        self.act("transfer")
        self.calendar()
        self.assertIn(FIRST_KIM, self.page())
        self.assertNotIn(RESIDENT, self.page())
        self.assertEqual(len(self.lab.wednesday.existing()), 4)
        self.assert_reserved()
        self.staff()
        self.assertIn("Coverage needs review", self.page())

    def test_transfer_during_offer_lookup_also_filters_calendar(self):
        self.offer()
        compare = self.cover._options

        def transfer(originals, provider):
            options = compare(originals, provider)
            self.lab.roster.transfer("move", self.lab.original_period("A", "A4"), DESTINATION, "B", at=NOW)
            return options

        with patch.object(self.cover, "_options", transfer):
            page = self.page()
        self.assertNotIn(REPLACEMENT, page)
        self.assertNotIn(RESIDENT, page)
        self.assertIn("Resident A1", page)
        self.assert_reserved()

    def test_transfer_before_callout_holds_remaining_visits(self):
        self.switch("planner")
        self.act("transfer")
        self.act("standing")
        self.assertIn("Simulate Dr. Lee calling out", self.page())
        self.act("callout")
        self.assertNotIn(OFFER_KIM, self.page())
        self.calendar()
        self.assertNotIn(FIRST, self.page())
        self.assertEqual(len(self.lab.wednesday.existing()), 3)
        self.assert_reserved()

    def test_clearing_leave_cannot_reverse_an_approved_change_or_reopen_capacity(self):
        token = self.offer()
        self.act(ACCEPT + token)
        self.lab.standing.leave.remove((LEE, NEXT_DAY))
        self.assertIn(FIRST_KIM, self.page())
        self.assertEqual(len(self.lab.wednesday.existing()), 8)
        self.assertNotIn(NEXT_DAY, self.lab.standing._windows())
        self.assert_reserved()

    def test_two_different_needs_for_one_resident_are_reviewed_together(self):
        need = Need("A1", "followup", 15, NEXT_DAY)
        row = Occurrence(need, "available", "", self.book.remaining[0])
        self.book.confirm(self.lab.actor, (row,), self.lab.original_period("A", "A1").start, "another")
        self.offer()
        self.assertIn("10:00 – 10:15", self.page())
        self.act(ACCEPT + self.token())
        self.assertIn(FIRST_KIM, self.page())
        self.assertEqual(len(self.cover.replacements()), 3)

    def test_transfer_at_final_roster_check_discards_entire_response(self):
        self.offer()
        roster = self.lab.roster
        snapshot = roster.active_periods
        calls = 0

        def transfer(*args):
            nonlocal calls
            calls += 1
            if calls == 2:
                roster.transfer("move", self.lab.original_period("A", "A4"), DESTINATION, "B", at=NOW)
            return snapshot(*args)

        with patch.object(roster, "active_periods", transfer):
            with self.assertRaises(PermissionError):
                self.page()
        self.assertEqual(calls, 2)
        page = self.page()
        self.assertNotIn(RESIDENT, page)
        self.assertNotIn(REPLACEMENT, page)
        self.assertIn("Resident A1", page)
        self.assert_reserved()

    def test_covered_followup_does_not_discharge_a_checkup(self):
        need = Need("A2", "followup", 15, NEXT_DAY)
        row = Occurrence(need, "available", "", self.book.remaining[0])
        self.book.confirm(self.lab.actor, (row,), self.lab.original_period("A", "A2").start, "another")
        token = self.offer()
        self.act(ACCEPT + token)
        existing = [v for v in self.lab.wednesday.existing() if v.patient == "A2"]
        self.assertEqual(len(existing), 1)
        self.assertEqual(existing[0].reference, "followup")
        self.assertEqual(existing[0].provider, KIM)
        self.act("back")
        self.act("series")
        self.act("preview", subject=["A2"], cadence=[self.lab.cadence])
        self.assertEqual(self.lab.occurrences()[0].status, "pending")

    def test_reselecting_same_grant_after_review_cannot_approve(self):
        token = self.offer()
        resolve = self.cover.review.resolve

        def reselect(*args, **kwargs):
            visits = resolve(*args, **kwargs)
            self.lab.selection = self.lab.session.switch(self.lab.access("facility").id)
            return visits

        with patch.object(self.cover.review, "resolve", reselect):
            with self.assertRaises(PermissionError):
                self.act(ACCEPT + token)
        self.assertEqual(self.cover.book.current.status, "proposed")
        self.assert_reserved()

    def check_last_read(self, method, change):
        token = self.offer()
        original = getattr(self.cover, method)
        respond = self.cover.book.respond
        calls = 0

        def invalidate(*args):
            nonlocal calls
            result = original(*args)
            calls += 1
            if calls == 2:
                change()
            return result

        def decide(*args, **kwargs):
            with patch.object(self.cover, method, invalidate):
                return respond(*args, **kwargs)

        with patch.object(self.cover.book, "respond", decide):
            with self.assertRaises(PermissionError):
                self.act(ACCEPT + token)
        self.assertEqual(calls, 2)
        self.assertEqual(self.cover.book.current.status, "proposed")
        self.assert_reserved()

    def test_revoke_during_last_comparison_cannot_finish_decision(self):
        self.check_last_read("_options", lambda: self.lab.store.revoke(self.lab.access("facility").id))

    def test_new_commitment_during_final_admission_lookup_blocks_acceptance(self):
        def schedule():
            self.cover.busy += (Segment(NEXT_DAY, KIM, 15, confirmed=True, start=540),)

        self.check_last_read("_current", schedule)
