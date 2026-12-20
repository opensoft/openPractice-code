"""Synthetic practice and facility decisions for later rounds capacity."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from threading import Barrier
from unittest import TestCase

from open_practice.group_scheduling import Need, Segment
from open_practice.rounds_offers import OfferBook


DAY = date(2027, 1, 8)
ADMITTED = datetime(2026, 12, 1, 8, tzinfo=timezone.utc)
WINDOW = Segment(DAY, "doc", 45, mode="on-demand", confirmed=True, start=540)
FIRST = Need("A1", "review", 15)
SECOND = Need("A2", "review", 15)
THIRD = Need("A3", "review", 15)


class OfferTests(TestCase):
    def setUp(self):
        self.grants = {("practice", "propose"), ("staff", "propose"),
                       ("facility", "accept"), ("facility", "decline")}
        self.periods = dict.fromkeys(("A1", "A2", "A3"), ADMITTED)
        self.book = OfferBook(WINDOW, authorize=self.authorize)

    def authorize(self, actor, action, need, admitted):
        return (actor, action) in self.grants and self.periods.get(need.patient) == admitted

    def propose(self, need=FIRST, key="original"):
        return self.book.propose("practice", need, ADMITTED, key)

    def test_proposal_holds_capacity_acceptance_preserves_it_and_retries_do_not_book_again(self):
        offer = self.propose()
        self.assertEqual((offer.need, offer.status, offer.start, offer.end), (FIRST, "proposed", 540, 555))
        self.assertEqual(self.book.remaining, 30)
        local = ADMITTED.astimezone(timezone(timedelta(hours=-7)))
        self.assertEqual(self.book.propose("staff", FIRST, local, "second-shift"), offer)
        accepted = self.book.respond("facility", offer.reference, "accept")
        self.assertEqual(accepted, replace(offer, status="accepted"))
        self.assertEqual(self.book.respond("facility", offer.reference, "accept"), accepted)
        self.assertEqual(self.propose(), accepted)
        self.assertEqual(self.book.offers, (accepted,))
        self.assertEqual(self.book.remaining, 30)
        with self.assertRaises(ValueError):
            self.book.respond("facility", offer.reference, "decline")

    def test_decline_releases_exact_interval_stale_response_cannot_take_reused_slot(self):
        original = self.propose()
        later = self.propose(SECOND, "later")
        declined = self.book.respond("facility", original.reference, "decline")
        self.assertEqual((declined.status, self.book.remaining), ("declined", 30))
        fresh = self.propose(FIRST, "fresh")
        self.assertNotEqual(fresh.reference, original.reference)
        self.assertEqual((fresh.start, fresh.end, later.start), (540, 555, 555))
        self.assertEqual(self.propose(), declined)
        self.assertEqual(self.book.respond("facility", original.reference, "decline"), declined)
        with self.assertRaises(ValueError):
            self.book.respond("facility", original.reference, "accept")
        self.assertEqual(self.book.offers, (declined, later, fresh))
        self.assertEqual(self.book.remaining, 15)

    def test_fragmented_minutes_cannot_be_joined_or_extend_past_the_window(self):
        first = self.propose()
        middle = self.propose(SECOND, "middle")
        self.book.respond("facility", first.reference, "decline")
        self.assertEqual(self.book.remaining, 30)
        longer = replace(THIRD, minutes=20)
        with self.assertRaises(ValueError):
            self.propose(longer, "long")
        self.book.respond("facility", middle.reference, "decline")
        result = self.propose(longer, "long")
        self.assertEqual((result.start, result.end), (540, 560))

    def test_reject_unconfirmed_window_incompatible_terms_and_missing_data(self):
        pending = replace(WINDOW, confirmed=False)
        with self.assertRaises(ValueError):
            OfferBook(pending, authorize=self.authorize)
        for invalid in (replace(FIRST, minutes=None), replace(FIRST, provider="other"),
                        replace(FIRST, day=DAY + timedelta(days=1))):
            with self.assertRaises(ValueError):
                self.propose(invalid)
        naive = ADMITTED.replace(tzinfo=None)
        with self.assertRaises(ValueError):
            self.book.propose("practice", FIRST, naive, "key")
        with self.assertRaises(ValueError):
            self.book.respond("facility", "missing", "publish")
        with self.assertRaises(PermissionError):
            self.book.respond("facility", "missing", "decline")
        self.assertEqual(self.book.offers, ())
        matching = replace(FIRST, day=DAY, provider="doc")
        self.assertEqual(self.propose(matching).need, matching)

    def test_conflicting_key_or_changed_estimate_never_consumes_more_time(self):
        offer = self.propose()
        changed = replace(FIRST, minutes=30)
        with self.assertRaises(ValueError):
            self.propose(SECOND)
        with self.assertRaises(ValueError):
            self.propose(changed, "different-key")
        self.assertEqual(self.book.offers, (offer,))
        self.assertEqual(self.book.remaining, 30)

    def test_access_is_action_specific_and_rechecked_on_each_retry(self):
        with self.assertRaises(PermissionError):
            self.book.propose("facility", FIRST, ADMITTED, "other")
        offer = self.propose()
        with self.assertRaises(PermissionError):
            self.book.respond("practice", offer.reference, "accept")
        self.book.respond("facility", offer.reference, "accept")
        self.grants.clear()
        with self.assertRaises(PermissionError):
            self.book.respond("facility", offer.reference, "accept")
        with self.assertRaises(PermissionError):
            self.propose()

    def test_readmission_does_not_reopen_prior_offer_or_expose_it_to_new_service(self):
        offer = self.propose()
        self.periods["A1"] = ADMITTED + timedelta(days=7)
        with self.assertRaises(PermissionError):
            self.book.respond("facility", offer.reference, "accept")
        with self.assertRaises(PermissionError):
            self.propose()
        current = self.book.propose("practice", FIRST, self.periods["A1"], "new")
        self.assertEqual((current.service_start, current.start), (self.periods["A1"], offer.end))
        self.assertEqual(self.book.offers, (offer, current))

    def test_revocation_during_lookup_leaves_hold_or_free_slot_unchanged(self):
        reads = iter((True, 1, True, True, True, False))
        book = OfferBook(WINDOW, authorize=lambda *args: next(reads))
        with self.assertRaises(PermissionError):
            book.propose("practice", FIRST, ADMITTED, "key")
        self.assertEqual(book.remaining, WINDOW.minutes)
        held = book.propose("practice", FIRST, ADMITTED, "key")
        with self.assertRaises(PermissionError):
            book.respond("facility", held.reference, "decline")
        self.assertEqual(book.offers, (held,))
        self.assertEqual(book.remaining, 30)

    def race(self, action, values):
        barrier = Barrier(2)

        def worker(value):
            barrier.wait(timeout=5)
            try:
                return action(value)
            except ValueError:
                return None

        with ThreadPoolExecutor(max_workers=2) as pool:
            return [result for result in pool.map(worker, values) if result is not None]

    def test_concurrent_proposals_and_opposite_decisions_have_one_winner(self):
        def propose(need):
            return self.propose(need, need.patient)

        first, retry = self.race(propose, (FIRST, FIRST))
        self.assertEqual(first, retry)
        self.assertEqual(self.book.remaining, 30)
        second = replace(SECOND, minutes=30)
        third = replace(THIRD, minutes=30)
        winner, = self.race(propose, (second, third))
        self.assertEqual((winner.start, winner.end, self.book.remaining), (555, 585, 0))

        def respond(action):
            return self.book.respond("facility", winner.reference, action)

        decision, = self.race(respond, ("accept", "decline"))
        self.assertEqual(self.book.offers, (first, decision))
        self.assertEqual(self.book.remaining, 30 if decision.status == "declined" else 0)
