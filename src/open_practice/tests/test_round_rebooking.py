"""Returning a synthetic visit to later rounds never changes the standing book."""

from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from unittest import TestCase

from open_practice.group_scheduling import Need, Segment
from open_practice.recurring_rounds import Pattern, preview_recurring
from open_practice.round_rebooking import follow_up_options, options
from open_practice.standing_book import Reservation, StandingBook


MON = date(2027, 1, 4)
WED = MON + timedelta(days=2)
FRI = MON + timedelta(days=4)
NEXT = MON + timedelta(days=7)
ADMITTED = datetime(2026, 12, 1, tzinfo=timezone.utc)
SOURCE = Reservation(Need("A1", "checkup", 15, MON), ADMITTED, "kim", 540, 555)
FLEX = Segment(WED, "kim", 30, "flexible", True, 600)
DEMAND = Segment(FRI, "lee", 30, "on-demand", True, 630)


class RebookingTests(TestCase):
    def test_weekly_book_keeps_other_reservations_and_exact_remaining_windows(self):
        book = StandingBook((
            Segment(MON, "kim", 30, confirmed=True, start=540), FLEX, DEMAND,
            Segment(NEXT, "kim", 30, confirmed=True, start=540),
        ), authorize=lambda *_: True)

        def reserve(patient, weekdays, key):
            rows = preview_recurring(
                Need(patient, "checkup", 15), Pattern(MON, weekdays, count=2), book.remaining,
                authorize=lambda _: True, in_service=lambda _: True,
            )
            return book.confirm("staff", rows, ADMITTED, key)

        source, _ = reserve("A1", (0,), "mondays")
        reserve("A2", (2, 4), "wednesday-friday")
        remaining, bookings = book.remaining, book.bookings
        choices = options(source, remaining[::-1], bookings[::-1])
        self.assertEqual(choices, (replace(FLEX, start=615, minutes=15), replace(DEMAND, start=645, minutes=15)))
        self.assertIs(choices[0], remaining[1])
        self.assertIs(choices[1], remaining[2])
        self.assertEqual((book.remaining, book.bookings), (remaining, bookings))

    def test_spacing_on_both_sides_counts_all_references_but_not_other_alternatives(self):
        other = replace(SOURCE, need=replace(SOURCE.need, reference="review", day=FRI))
        days = tuple(replace(FLEX, day=MON + timedelta(days=i)) for i in range(8))
        bookings = (other, SOURCE)
        self.assertEqual(options(SOURCE, days, bookings, min_days=2), (days[1], days[2], days[6], days[7]))
        self.assertEqual(options(SOURCE, days[4:5], bookings), ())
        self.assertEqual(options(SOURCE, days, bookings, min_days=8), ())

    def test_only_the_missed_reservation_is_exempt_from_minimum_spacing(self):
        monday = replace(FLEX, day=MON)
        self.assertEqual(options(SOURCE, (monday, FLEX), (SOURCE,), min_days=7), (FLEX,))
        other = replace(SOURCE, need=replace(SOURCE.need, reference="review"), start=555, end=570)
        self.assertEqual(options(SOURCE, (monday, FLEX), (SOURCE, other), min_days=7), ())

    def test_unavailable_dates_insufficient_capacity_and_past_windows_are_excluded(self):
        for window in (
            replace(FLEX, day=MON - timedelta(days=1)), replace(FLEX, day=MON),
            replace(FLEX, minutes=0), replace(FLEX, minutes=14), replace(DEMAND, confirmed=False),
            replace(FLEX, confirmed=False), replace(FLEX, mode="fixed", confirmed=False),
        ):
            with self.subTest(window=window):
                self.assertEqual(options(SOURCE, (window,), (SOURCE,)), ())
        self.assertEqual(options(SOURCE, (), (SOURCE,)), ())

    def test_only_a_required_clinician_blocks_an_otherwise_available_provider(self):
        restricted = replace(SOURCE, need=replace(SOURCE.need, provider="kim"))
        self.assertEqual(options(restricted, (DEMAND, FLEX), (restricted,)), (FLEX,))
        self.assertEqual(options(SOURCE, (DEMAND, FLEX), (SOURCE,)), (FLEX, DEMAND))

    def test_source_must_match_the_exact_occurrence_and_admission(self):
        for bookings in (
            (), (replace(SOURCE, service_start=ADMITTED + timedelta(days=1)),),
            (replace(SOURCE, start=555, end=570),), (replace(SOURCE, provider="lee"),),
            (replace(SOURCE, need=replace(SOURCE.need, reference="other")),),
            (SOURCE, SOURCE), (SOURCE, replace(SOURCE, start=555, end=570)),
        ):
            with self.subTest(bookings=bookings), self.assertRaises(ValueError):
                options(SOURCE, (FLEX,), bookings)

    def test_reject_duplicate_windows_overlap_and_changes_to_booked_clinician(self):
        prior = replace(SOURCE, need=replace(SOURCE.need, patient="A2", day=WED), start=585, end=600)
        for windows in ((FLEX, FLEX), (FLEX, replace(FLEX, start=700)),
                        (replace(FLEX, start=599),), (replace(FLEX, provider="lee"),)):
            with self.subTest(windows=windows), self.assertRaises(ValueError):
                options(SOURCE, windows, (prior, SOURCE))
        for booking in (replace(prior, start=541, end=556, need=replace(prior.need, day=MON)),
                        replace(prior, provider="lee", need=replace(prior.need, day=MON))):
            with self.subTest(booking=booking), self.assertRaises(ValueError):
                options(SOURCE, (DEMAND,), (SOURCE, booking))

    def test_invalid_snapshots_and_spacing_fail_closed(self):
        for bad in (
            None, replace(SOURCE, need=None), replace(SOURCE, need=replace(SOURCE.need, day=None)),
            replace(SOURCE, need=replace(SOURCE.need, minutes=None)), replace(SOURCE, end=554),
            replace(SOURCE, need=replace(SOURCE.need, provider="lee")), replace(SOURCE, provider=" "),
            replace(SOURCE, service_start=ADMITTED.replace(tzinfo=None)), replace(SOURCE, start=540.0),
        ):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                options(bad, (FLEX,), (SOURCE,))
            with self.subTest(booking=bad), self.assertRaises(ValueError):
                options(SOURCE, (FLEX,), (SOURCE, bad))
        for windows, bookings in (([FLEX], (SOURCE,)), ((FLEX,), [SOURCE]), ((None,), (SOURCE,))):
            with self.subTest(windows=windows, bookings=bookings), self.assertRaises(ValueError):
                options(SOURCE, windows, bookings)
        for minimum in (True, 0, -1, 1.5):
            with self.subTest(minimum=minimum), self.assertRaises(ValueError):
                options(SOURCE, (FLEX,), (SOURCE,), min_days=minimum)


class FollowUpTests(TestCase):
    def test_seen_visit_requires_the_actual_clinician_and_full_duration_in_date_order(self):
        exact = replace(FLEX, minutes=15)
        later = replace(DEMAND, provider="kim", day=NEXT)
        short = replace(FLEX, day=WED + timedelta(days=1), minutes=14)
        pending = replace(FLEX, day=FRI + timedelta(days=1), confirmed=False)
        windows = (later, DEMAND, short, pending, exact)
        choices = follow_up_options(SOURCE, windows, (SOURCE,))
        self.assertEqual(choices, (exact, later))
        self.assertIs(choices[0], exact)
        self.assertIs(choices[1], later)
        self.assertEqual(options(SOURCE, windows, (SOURCE,)), (exact, DEMAND, later))

    def test_spacing_includes_seen_visit_and_both_sides_of_other_bookings(self):
        windows = tuple(replace(FLEX, day=MON + timedelta(days=i)) for i in range(8))
        other = replace(SOURCE, need=replace(SOURCE.need, day=FRI, reference="review"))
        bookings = (other, SOURCE)
        self.assertEqual(follow_up_options(SOURCE, windows, bookings, min_days=2),
                         (windows[2], windows[6], windows[7]))
        self.assertEqual(follow_up_options(SOURCE, windows, bookings, min_days=4), ())

    def test_dated_requests_protect_spacing_without_blocking_other_residents(self):
        dates = tuple(replace(FLEX, day=MON + timedelta(days=i)) for i in range(7))
        requests = (Need("A1", "review", day=FRI), Need("A2", "review", day=WED),
                    Need("A1", "undated", 30))
        choices = follow_up_options(SOURCE, dates, (SOURCE,), requested=requests, min_days=2)
        self.assertEqual(choices, (dates[2], dates[6]))

    def test_reject_invalid_demand_missing_original_and_invalid_spacing(self):
        for requests in (None, [SOURCE.need], (SOURCE,), (None,)):
            with self.subTest(requests=requests), self.assertRaises(ValueError):
                follow_up_options(SOURCE, (FLEX,), (SOURCE,), requested=requests)
        with self.assertRaises(ValueError):
            follow_up_options(SOURCE, (FLEX,), ())
        with self.assertRaises(ValueError):
            follow_up_options(SOURCE, (FLEX,), (SOURCE,), min_days=True)
