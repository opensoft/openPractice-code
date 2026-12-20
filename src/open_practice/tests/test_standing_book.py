"""Synthetic confirmations from real recurring-round previews."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from threading import Barrier
from unittest import TestCase

from open_practice.group_scheduling import Need, Segment
from open_practice.recurring_rounds import Pattern, preview_recurring
from open_practice.standing_book import StandingBook


MON = date(2027, 1, 4)
WED = MON + timedelta(days=2)
FRI = MON + timedelta(days=4)
ADMITTED = datetime(2026, 12, 1, 8, tzinfo=timezone.utc)
RESIDENT = Need("A1", "therapy", 15)
OTHER = Need("A2", "therapy", 15)
WEEK = (
    Segment(MON, "doc", 30, confirmed=True, start=540),
    Segment(WED, "doc", 15, "flexible", confirmed=True, start=600),
    Segment(FRI, "other", 30, "on-demand", confirmed=True, start=630),
)


def preview(book, need=RESIDENT, **options):
    return preview_recurring(
        need, Pattern(MON, (0, 2, 4), count=3), book.remaining,
        authorize=lambda n: True, in_service=lambda n: True, **options,
    )


class StandingBookTests(TestCase):
    def setUp(self):
        self.access = {"day", "evening"}
        self.periods = {"A1": ADMITTED, "A2": ADMITTED}
        self.book = StandingBook(reversed(WEEK), authorize=self.authorize)
        self.rows = preview(self.book)

    def authorize(self, actor, need, admitted, segment):
        return actor in self.access and self.periods[need.patient] == admitted and need.day == segment.day

    def confirm(self, rows, key="series"):
        return self.book.confirm("day", rows, ADMITTED, key)

    def test_selected_dates_use_published_starts_and_leave_other_dates_open(self):
        monday, _, friday = self.rows
        booked = self.confirm((friday, monday))
        self.assertEqual(self.book.bookings, booked)
        self.assertEqual([(r.need.day, r.provider, r.start, r.end) for r in booked],
                         [(FRI, "other", 630, 645), (MON, "doc", 540, 555)])
        self.assertEqual([(s.start, s.minutes) for s in self.book.remaining], [(555, 15), (600, 15), (645, 15)])
        regenerated = preview(self.book, existing=[r.need for r in booked])
        self.assertEqual([o.status for o in regenerated], ["existing", "available", "existing"])
        second = self.confirm(preview(self.book, OTHER), "other")
        self.assertEqual([(r.start, r.end) for r in second], [(555, 570), (600, 615), (645, 660)])
        self.assertEqual([s.minutes for s in self.book.remaining], [0, 0, 0])
        self.assertEqual(self.confirm((friday, monday)), booked)
        self.assertEqual(len(self.book.bookings), 5)

    def test_final_stale_date_or_altered_segment_cannot_partially_consume_capacity(self):
        self.confirm(preview(self.book, OTHER)[2:], "other")
        remaining, bookings = self.book.remaining, self.book.bookings
        with self.assertRaises(ValueError):
            self.confirm(self.rows)
        for changed in (replace(WEEK[0], start=545), replace(WEEK[0], minutes=25),
                        replace(WEEK[0], provider="other"), replace(WEEK[0], confirmed=False)):
            altered = replace(self.rows[0], segment=changed)
            with self.assertRaises(ValueError):
                self.confirm((self.rows[1], altered))
        self.assertEqual(self.book.remaining, remaining)
        self.assertEqual(self.book.bookings, bookings)
        self.assertEqual(len(self.confirm(preview(self.book))), 3)

    def test_refuse_duplicate_days_mixed_terms_and_nonavailable_occurrences(self):
        monday, wednesday, _ = self.rows
        other = preview(self.book, OTHER)[1]
        different = preview(self.book, replace(RESIDENT, reference="review"))[1]
        skipped = preview(self.book, skip={WED})[1]
        pending = preview(self.book, replace(RESIDENT, minutes=None))[1]
        for selection in (
            (), (monday, monday), (monday, other), (monday, different), (monday, skipped),
            (monday, pending), (replace(monday, segment=None),), (replace(monday, status="existing"),),
            (replace(monday, need=RESIDENT),), (replace(monday, need=replace(monday.need, minutes=None)),),
            (replace(monday, need=replace(monday.need, provider="other")),),
            (replace(wednesday, need=replace(wednesday.need, minutes=20)),),
            (monday, replace(wednesday, need=replace(wednesday.need, minutes=10))),
        ):
            with self.assertRaises(ValueError):
                self.confirm(selection)
        self.assertEqual(self.book.remaining, WEEK)
        self.assertEqual(self.book.bookings, ())

    def test_only_one_confirmed_segment_per_date_and_aware_admission(self):
        for segments in ((WEEK[0], replace(WEEK[0], start=800)), (replace(WEEK[2], confirmed=False),)):
            with self.assertRaises(ValueError):
                StandingBook(segments, authorize=self.authorize)
        naive = ADMITTED.replace(tzinfo=None)
        with self.assertRaises(ValueError):
            self.book.confirm("day", self.rows, naive, "key")
        with self.assertRaises(ValueError):
            self.confirm(self.rows, " ")
        local = ADMITTED.astimezone(timezone(timedelta(hours=-7)))
        initial = self.book.confirm("day", self.rows, local, "key")
        self.assertEqual(initial[0].service_start.tzinfo, timezone.utc)
        self.assertEqual(self.confirm(self.rows, "key"), initial)

    def test_retry_requires_exact_terms_and_another_key_cannot_duplicate_a_refreshed_date(self):
        first = self.confirm(self.rows[:1])
        with self.assertRaises(ValueError):
            self.confirm(self.rows[1:])
        regenerated = preview(self.book)
        with self.assertRaises(ValueError):
            self.confirm(regenerated, "different-key")
        with self.assertRaises(ValueError):
            self.book.confirm("evening", regenerated[:1], ADMITTED, "series")
        self.assertEqual(self.book.bookings, first)
        self.assertEqual(self.book.remaining[1:], WEEK[1:])

    def test_transfer_and_revocation_preserve_prior_commitments_without_replaying_receipts(self):
        first = self.confirm(self.rows[:1])
        remaining = self.book.remaining
        self.access.clear()
        with self.assertRaises(PermissionError):
            self.confirm(self.rows[:1])
        self.access.add("day")
        self.periods["A1"] = ADMITTED + timedelta(days=1)
        with self.assertRaises(PermissionError):
            self.confirm(self.rows[:1])
        with self.assertRaises(PermissionError):
            self.confirm(self.rows[1:], "more")
        with self.assertRaises(ValueError):
            self.book.confirm("day", self.rows[:1], self.periods["A1"], "series")
        self.assertEqual((self.book.remaining, self.book.bookings), (remaining, first))

    def test_late_change_in_earlier_grant_aborts_all_selected_dates(self):
        grants = {MON: True, WED: True, FRI: True}

        def authorize(actor, need, admitted, segment):
            if segment.day == FRI:
                grants[MON] = 1
            return grants[need.day]

        book = StandingBook(WEEK, authorize=authorize)
        with self.assertRaises(PermissionError):
            book.confirm("day", self.rows, ADMITTED, "key")
        self.assertEqual((book.remaining, book.bookings), (WEEK, ()))

    def race(self, submissions):
        barrier = Barrier(len(submissions))

        def confirm(args):
            actor, rows = args
            barrier.wait(timeout=5)
            try:
                return self.book.confirm(actor, rows, ADMITTED, "series")
            except ValueError:
                return ()

        with ThreadPoolExecutor(max_workers=len(submissions)) as pool:
            return list(pool.map(confirm, submissions))

    def test_concurrent_retries_share_one_receipt(self):
        first, replay = self.race([("day", self.rows), ("day", self.rows)])
        self.assertEqual(first, replay)
        self.assertEqual(len(first), 3)
        self.assertEqual(self.book.bookings, first)

    def test_competing_shifts_cannot_share_a_slot_or_partially_consume_other_dates(self):
        others = preview(self.book, OTHER)
        results = self.race([("day", self.rows[:2]), ("evening", others[1:])])
        self.assertEqual(sorted(map(len, results)), [0, 2])
        self.assertEqual(len(self.book.bookings), 2)
        self.assertEqual(sum(s.minutes for s in self.book.remaining), 45)
