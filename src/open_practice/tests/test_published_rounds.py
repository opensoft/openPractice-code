"""Synthetic acceptance for a facility reserving approved rounds capacity."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from threading import Barrier
from unittest import TestCase

from open_practice.group_scheduling import Need, Segment
from open_practice.published_rounds import RoundBook


DAY = date(2027, 1, 4)
ADMITTED = datetime(2026, 12, 1, 8, tzinfo=timezone.utc)
WINDOW = Segment(DAY, "doc", 30, confirmed=True, start=540)
FIRST = Need("A1", "review", 15)
SECOND = Need("A2", "review", 15)


class RoundBookTests(TestCase):
    def setUp(self):
        self.grants = {
            (actor, "practice", "A", patient): ADMITTED
            for actor in ("day", "evening") for patient in ("A1", "A2")
        }
        self.book = self.make()

    def make(self, segment=WINDOW, practice="practice", site="A"):
        return RoundBook(practice, site, segment, authorize=lambda *scope: self.grants.get(scope))

    def test_stale_admission_does_not_consume_capacity(self):
        prior = ADMITTED - timedelta(days=10)
        with self.assertRaises(PermissionError):
            self.book.reserve("day", FIRST, "stale", expected_service_start=prior)
        self.assertEqual(self.book.receipts, ())
        self.assertEqual(self.book.remaining, WINDOW.minutes)

    def test_fixed_and_flexible_hours_never_extend_for_overflow_or_missing_duration(self):
        for mode in ("fixed", "flexible"):
            book = self.make(replace(WINDOW, mode=mode))
            first = book.reserve("day", FIRST, "one")
            self.assertEqual((first.status, first.start, first.end), ("booked", 540, 555))
            large = Need("A1", "longer", 20)
            overflow = book.reserve("day", large, "two")
            unknown = book.reserve("day", Need("A2", "unknown"), "three")
            self.assertIn("capacity", overflow.reason)
            self.assertIn("duration", unknown.reason)
            self.assertEqual(book.remaining, 15)
            last = book.reserve("day", SECOND, "four")
            self.assertEqual((last.start, last.end), (555, 570))
            full = book.reserve("day", Need("A2", "extra", 5), "five")
            for receipt in (overflow, unknown, full):
                self.assertEqual((receipt.status, receipt.start, receipt.end), ("requested", None, None))
            self.assertEqual(book.reserve("evening", large, "overflow"), overflow)
            self.assertEqual(book.receipts, (first, overflow, unknown, last, full))
            self.assertEqual((book.remaining, book.segment.minutes), (0, 30))

    def test_duplicate_on_another_shift_claims_one_slot_and_binds_both_retry_keys(self):
        first = self.book.reserve("day", FIRST, "key")
        self.assertEqual(self.book.reserve("day", FIRST, "key"), first)
        self.assertEqual(self.book.reserve("evening", FIRST, "other"), first)
        self.assertEqual(self.book.receipts, (first,))
        with self.assertRaises(ValueError):
            self.book.reserve("evening", SECOND, "other")
        changed = replace(FIRST, minutes=10)
        with self.assertRaises(ValueError):
            self.book.reserve("day", changed, "new")
        self.assertEqual(self.book.remaining, 15)
        second = self.book.reserve("evening", SECOND, "key")
        self.assertEqual(self.book.receipts, (first, second))

    def test_each_call_and_retry_rechecks_the_exact_site_practice_and_resident(self):
        for book in (self.make(practice="other"), self.make(site="B")):
            with self.assertRaises(PermissionError):
                book.reserve("day", FIRST, "key")
        first = self.book.reserve("day", FIRST, "key")
        del self.grants["day", "practice", "A", "A1"]
        with self.assertRaises(PermissionError):
            self.book.reserve("day", FIRST, "key")
        with self.assertRaises(PermissionError):
            self.book.reserve("unknown", FIRST, "copy")
        self.assertEqual(self.book.receipts, (first,))

    def test_new_service_period_does_not_reactivate_or_release_an_old_booking(self):
        first = self.book.reserve("day", FIRST, "original")
        later = ADMITTED + timedelta(days=15)
        self.grants["day", "practice", "A", "A1"] = later
        with self.assertRaises(PermissionError):
            self.book.reserve("day", FIRST, "original")
        self.assertEqual(self.book.remaining, 15)
        current = self.book.reserve("day", FIRST, "new")
        self.assertEqual((first.service_start, current.service_start), (ADMITTED, later))
        self.assertEqual(current.start, first.end)
        self.assertEqual(self.book.remaining, 0)

    def test_final_recheck_rejects_transfer_or_revocation_before_consuming_capacity(self):
        for changed in (None, ADMITTED.replace(tzinfo=None), ADMITTED + timedelta(days=1)):
            reads = iter((ADMITTED, changed))
            book = RoundBook("practice", "A", WINDOW, authorize=lambda *args: next(reads))
            with self.assertRaises(PermissionError):
                book.reserve("day", FIRST, "reserve")
            self.assertEqual((book.remaining, book.receipts), (30, ()))

    def test_equivalent_service_instants_deduplicate_and_retries_also_recheck(self):
        local = ADMITTED.astimezone(timezone(timedelta(hours=-7)))
        reads = iter((local, ADMITTED, ADMITTED, local, ADMITTED, None))
        book = RoundBook("practice", "A", WINDOW, authorize=lambda *args: next(reads))
        receipt = book.reserve("day", FIRST, "one")
        self.assertEqual(receipt.service_start.tzinfo, timezone.utc)
        self.assertEqual(book.reserve("evening", FIRST, "two"), receipt)
        with self.assertRaises(PermissionError):
            book.reserve("day", FIRST, "one")
        self.assertEqual((book.remaining, book.receipts), (15, (receipt,)))

    def test_unpublished_blocks_and_incompatible_provider_or_date_are_rejected(self):
        for invalid in (replace(WINDOW, confirmed=False), replace(WINDOW, mode="on-demand"), None):
            with self.assertRaises(ValueError):
                self.make(invalid)
        for invalid in (replace(FIRST, provider="other"), replace(FIRST, day=DAY + timedelta(days=1)), None):
            with self.assertRaises(ValueError):
                self.book.reserve("day", invalid, "key")
        with self.assertRaises(ValueError):
            self.book.reserve("day", FIRST, " ")
        matching = replace(FIRST, day=DAY, provider="doc")
        receipt = self.book.reserve("day", matching, "key")
        self.assertEqual((receipt.need, receipt.start), (matching, 540))

    def race(self, needs):
        book = self.make(replace(WINDOW, minutes=15))
        barrier = Barrier(len(needs))

        def reserve(pair):
            actor, need = pair
            barrier.wait(timeout=5)
            return book.reserve(actor, need, "reserve")

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = tuple(pool.map(reserve, zip(("day", "evening"), needs)))
        self.assertEqual(book.remaining, 0)
        self.assertCountEqual(book.receipts, set(results))
        return results

    def test_concurrent_shifts_cannot_overbook_or_duplicate_a_submission(self):
        first, duplicate = self.race((FIRST, FIRST))
        self.assertEqual(first, duplicate)
        different = self.race((FIRST, SECOND))
        self.assertCountEqual([r.status for r in different], ["booked", "requested"])
