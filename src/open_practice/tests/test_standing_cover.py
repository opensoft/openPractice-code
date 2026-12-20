"""A synthetic callout on one day of an already booked series."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from threading import Barrier
from unittest import TestCase

from open_practice.group_scheduling import Need, Segment
from open_practice.recurring_rounds import Pattern, preview_recurring
from open_practice.standing_book import StandingBook
from open_practice.standing_cover import CoverBook


DAY = date(2027, 1, 4)
ADMITTED = datetime(2026, 12, 1, 8, tzinfo=timezone.utc)
PUBLISHED = Segment(DAY, "original", 30, confirmed=True, start=540)
COVER = replace(PUBLISHED, provider="substitute")


class StandingCoverTests(TestCase):
    def setUp(self):
        self.standing = StandingBook([PUBLISHED], authorize=lambda *args: True)
        for patient in ("A1", "A2"):
            rows = preview_recurring(
                Need(patient, "therapy", 15), Pattern(DAY, (0,), count=1), self.standing.remaining,
                authorize=lambda n: True, in_service=lambda n: True,
            )
            self.standing.confirm("facility", rows, ADMITTED, patient)
        self.originals = self.standing.bookings
        self.grants = {("practice", "propose"), ("facility", "accept"), ("facility", "decline"),
                       ("another", "accept")}
        self.book = CoverBook(authorize=self.authorize)

    def authorize(self, actor, action, originals, segment):
        return (actor, action) in self.grants and originals == self.originals and segment.day == DAY

    def propose(self, segment=COVER, key="callout"):
        return self.book.propose("practice", self.originals, segment, key)

    def test_accept_preserves_original_reservations_and_attributes_each_decision_once(self):
        self.assertIsNone(self.book.current)
        proposal = self.propose()
        self.assertEqual((proposal.proposed_by, proposal.status, proposal.decided_by),
                         ("practice", "proposed", None))
        self.assertEqual((proposal.originals, proposal.segment), (self.originals, COVER))
        self.assertEqual(self.propose(), proposal)
        accepted = self.book.respond("facility", proposal.reference, "accept")
        self.assertEqual(accepted, replace(proposal, status="accepted", decided_by="facility"))
        self.assertEqual(self.book.respond("facility", proposal.reference, "accept"), accepted)
        self.assertEqual(self.propose(), accepted)
        self.assertEqual(self.book.history, (accepted,))
        self.assertEqual(self.book.current, accepted)
        self.assertEqual(self.standing.bookings, self.originals)
        self.assertEqual(self.standing.remaining[0].minutes, 0)
        with self.assertRaises(ValueError):
            self.propose(key="after-acceptance")
        with self.assertRaises(ValueError):
            self.book.respond("another", proposal.reference, "accept")
        with self.assertRaises(ValueError):
            self.book.respond("facility", proposal.reference, "decline")

    def test_decline_reopens_day_with_a_new_reference_and_blocks_stale_responses(self):
        first = self.propose()
        alternate = replace(COVER, provider="backup")
        with self.assertRaises(ValueError):
            self.propose(alternate)
        with self.assertRaises(ValueError):
            self.propose(alternate, "different")
        declined = self.book.respond("facility", first.reference, "decline")
        self.assertEqual(self.book.current, declined)
        self.assertEqual(self.book.respond("facility", first.reference, "decline"), declined)
        fresh = self.propose(alternate, "different")
        self.assertNotEqual(fresh.reference, first.reference)
        self.assertEqual(self.propose(), declined)
        for action in ("accept", "decline"):
            with self.assertRaises(PermissionError):
                self.book.respond("facility", first.reference, action)
        self.assertEqual(self.book.current, fresh)
        self.assertEqual(self.book.history, (declined, fresh))

    def test_decline_cannot_repurpose_the_book_for_another_clinician_or_date(self):
        book = CoverBook(authorize=lambda *args: True)
        proposal = book.propose("practice", self.originals, COVER, "original")
        declined = book.respond("facility", proposal.reference, "decline")
        other = tuple(replace(v, provider="other") for v in self.originals)
        with self.assertRaises(ValueError):
            book.propose("practice", other, COVER, "another")
        later = replace(COVER, day=DAY + timedelta(days=1))
        new_day = tuple(replace(v, need=replace(v.need, day=later.day)) for v in self.originals)
        with self.assertRaises(ValueError):
            book.propose("practice", new_day, later, "later")
        self.assertEqual(book.history, (declined,))

    def test_must_cover_exact_visit_times_on_the_original_day_with_confirmed_substitute(self):
        for changed in (
            {"confirmed": False}, {"start": 541}, {"minutes": 29}, {"day": DAY + timedelta(days=1)},
            {"provider": "original"},
        ):
            segment = replace(COVER, **changed)
            with self.assertRaises(ValueError):
                self.propose(segment)
        self.assertEqual(self.book.history, ())

    def test_reject_malformed_mixed_overlapping_and_provider_restricted_visits(self):
        first, second = self.originals
        for invalid in (
            (), (None,), (replace(first, provider=""),), (replace(first, service_start=None),),
            (replace(first, service_start=ADMITTED.replace(tzinfo=None)),),
            (replace(first, start=True),), (replace(first, end=554),),
            (replace(first, need=replace(first.need, provider="original")),),
            (replace(first, need=replace(first.need, day=None)),),
            (first, replace(second, need=first.need)),
            (first, replace(second, provider="different")),
            (replace(second, start=554, end=569), first),
        ):
            with self.assertRaises(ValueError):
                self.book.propose("practice", invalid, COVER, "bad")
        self.assertEqual(self.book.history, ())

    def test_recheck_current_set_and_grants_on_proposal_response_and_retry(self):
        with self.assertRaises(PermissionError):
            self.book.propose("facility", self.originals, COVER, "bad")
        with self.assertRaises(PermissionError):
            self.book.propose("practice", self.originals[:1], COVER, "bad")
        first = self.propose()
        with self.assertRaises(PermissionError):
            self.book.respond("practice", first.reference, "accept")
        self.grants.remove(("practice", "propose"))
        with self.assertRaises(PermissionError):
            self.propose()
        self.originals = (replace(self.originals[0], service_start=ADMITTED + timedelta(days=1)),
                          self.originals[1])
        with self.assertRaises(PermissionError):
            self.book.respond("facility", first.reference, "accept")
        self.assertEqual(self.book.current, first)
        self.originals = self.standing.bookings
        self.book.respond("facility", first.reference, "accept")
        self.grants.clear()
        with self.assertRaises(PermissionError):
            self.book.respond("facility", first.reference, "accept")

    def test_late_revocation_preserves_complete_history(self):
        reads = iter((True, 1, True, True, True, False))
        book = CoverBook(authorize=lambda *args: next(reads))
        with self.assertRaises(PermissionError):
            book.propose("practice", self.originals, COVER, "first")
        self.assertIsNone(book.current)
        offer = book.propose("practice", self.originals, COVER, "first")
        with self.assertRaises(PermissionError):
            book.respond("facility", offer.reference, "accept")
        self.assertEqual(book.history, (offer,))

    def test_unknown_action_reference_and_blank_identity_do_not_create_decisions(self):
        with self.assertRaises(ValueError):
            self.propose(key=" ")
        with self.assertRaises(ValueError):
            self.book.propose("", self.originals, COVER, "key")
        with self.assertRaises(ValueError):
            self.book.respond("facility", "reference", "publish")
        with self.assertRaises(PermissionError):
            self.book.respond("facility", "reference", "accept")
        self.assertEqual(self.book.history, ())

    def race(self, operation, choices):
        barrier = Barrier(2)

        def attempt(choice):
            barrier.wait(timeout=5)
            try:
                return operation(choice)
            except ValueError:
                return None

        with ThreadPoolExecutor(max_workers=2) as pool:
            return [value for value in pool.map(attempt, choices) if value is not None]

    def test_concurrent_proposals_and_opposite_decisions_have_one_winner(self):
        first, = self.race(lambda key: self.propose(key=key), ("a", "b"))
        self.assertEqual(self.book.history, (first,))
        final, = self.race(lambda action: self.book.respond("facility", first.reference, action),
                           ("accept", "decline"))
        self.assertEqual(self.book.history, (final,))
        self.assertEqual(final.decided_by, "facility")
        self.assertIn(final.status, ("accepted", "declined"))
