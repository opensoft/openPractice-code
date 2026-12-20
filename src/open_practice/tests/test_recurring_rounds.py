"""Synthetic acceptance for recurring requests independent of standing hours."""

from dataclasses import replace
from datetime import date, datetime, timedelta
from unittest import TestCase

from open_practice.group_scheduling import GroupSchedule, Need, Segment
from open_practice.recurring_rounds import Pattern, preview_recurring


MON = date(2027, 1, 4)
WED = MON + timedelta(days=2)
FRI = MON + timedelta(days=4)
NEXT = MON + timedelta(days=7)
RESIDENT = Need("resident", "therapy", 30)
TWICE = Pattern(MON, (0, 2), count=4, min_days=2)


def preview(pattern=TWICE, *, need=RESIDENT, segments=None, **changes):
    options = {"authorize": lambda n: True, "in_service": lambda n: True, **changes}
    if segments is None:
        segments = [Segment(day, "doc", 30) for day in pattern.dates()]
    return preview_recurring(need, pattern, segments, **options)


class RecurringRoundsTests(TestCase):
    def test_counts_and_inclusive_end_dates_match_and_partial_week_is_preserved(self):
        expected = (MON, WED, NEXT, NEXT + timedelta(days=2))
        self.assertEqual(TWICE.dates(), expected)
        self.assertEqual(Pattern(MON, (2, 0), through=expected[-1]).dates(), expected)
        self.assertEqual(Pattern(WED, (0, 2), through=NEXT).dates(), (WED, NEXT))
        self.assertEqual(Pattern(FRI, (0, 2), through=FRI).dates(), ())

    def test_four_week_interval_crosses_year_and_calendar_overflow_is_rejected(self):
        start = date(2026, 12, 28)
        monthly = Pattern(start, (0,), every_weeks=4, count=3)
        self.assertEqual(monthly.dates(), (start, date(2027, 1, 25), date(2027, 2, 22)))
        invalid = Pattern(date.max, (date.max.weekday(),), count=2)
        with self.assertRaises(ValueError):
            invalid.dates()

    def test_invalid_frequency_range_or_weekday_is_rejected(self):
        for changes in (
            {"start": datetime(2027, 1, 4)}, {"count": None}, {"through": FRI},
            {"through": MON, "start": FRI, "count": None}, {"count": True}, {"count": 0},
            {"every_weeks": 0}, {"min_days": 1.5}, {"weekdays": (0, 0)}, {"weekdays": ()},
            {"weekdays": (True,)}, {"weekdays": (7,)}, {"weekdays": (-1,)},
        ):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                replace(TWICE, **changes)
        dated = replace(RESIDENT, day=MON)
        with self.assertRaises(ValueError):
            preview(need=dated)
        with self.assertRaises(ValueError):
            preview(skip=[FRI])

    def test_unconfirmed_friday_stays_pending_without_losing_next_week(self):
        pattern = Pattern(MON, (0, 2, 4), count=4)
        friday = Segment(FRI, "doc", 30, mode="on-demand")
        regular = (Segment(MON, "doc", 30), Segment(WED, "doc", 30, "flexible"), Segment(NEXT, "doc", 30))
        rows = preview(pattern, segments=(*regular, friday))
        self.assertEqual([row.status for row in rows], ["available", "available", "pending", "available"])
        self.assertIn("confirmation", rows[2].reason)
        self.assertIsNone(rows[2].segment)
        confirmed = replace(friday, confirmed=True)
        updated = preview(pattern, segments=(confirmed, *regular))
        self.assertEqual(updated[2].segment, confirmed)
        self.assertEqual(updated[:2] + updated[3:], rows[:2] + rows[3:])

    def test_skip_preserves_series_length_and_does_not_move_other_dates(self):
        rows = preview(skip={WED})
        self.assertEqual([row.need.day for row in rows], list(TWICE.dates()))
        self.assertEqual([row.status for row in rows], ["available", "skipped", "available", "available"])
        self.assertIsNone(rows[1].segment)
        self.assertEqual(rows, preview(skip={WED}))

    def test_lost_permission_and_transfer_are_local_to_each_occurrence(self):
        checked = []

        def serves(need):
            checked.append(need.day)
            return need.day != NEXT

        rows = preview(authorize=lambda n: 1 if n.day == WED else True, in_service=serves)
        self.assertEqual([row.status for row in rows], ["available", "pending", "pending", "available"])
        self.assertNotIn(WED, checked)
        self.assertIn("permission", rows[1].reason)
        self.assertIn("service", rows[2].reason)
        self.assertIsNone(rows[1].segment)
        self.assertIsNone(rows[2].segment)

    def test_required_provider_and_minutes_cannot_be_substituted_or_split(self):
        visits = replace(RESIDENT, provider="doc")
        segments = [Segment(MON, "other", 90), Segment(WED, "doc", 20, "flexible"),
                    Segment(WED, "doc", 10, start=20), Segment(NEXT, "doc", 30)]
        rows = preview(need=visits, segments=segments)
        self.assertEqual([row.status for row in rows], ["pending", "pending", "available", "pending"])
        self.assertEqual(rows[2].segment.provider, "doc")
        unknown = preview(need=replace(RESIDENT, minutes=None))
        self.assertTrue(all(row.status == "pending" and "duration" in row.reason for row in unknown))

    def test_spacing_counts_available_and_existing_visits_but_not_skips(self):
        spaced = replace(TWICE, min_days=3)
        self.assertEqual([row.status for row in preview(spaced)],
                         ["available", "pending", "available", "pending"])
        self.assertEqual([row.status for row in preview(spaced, skip=[MON])],
                         ["skipped", "available", "available", "pending"])
        prior = [replace(RESIDENT, day=WED), replace(RESIDENT, day=NEXT)]
        rows = preview(spaced, existing=prior)
        self.assertEqual([row.status for row in rows], ["pending", "existing", "existing", "pending"])

    def test_regeneration_preserves_recorded_terms_and_rejects_conflicting_inputs(self):
        recorded = replace(RESIDENT, day=MON, provider="original")
        changed = replace(RESIDENT, minutes=15, provider="replacement")
        first = preview(need=changed, existing=(recorded, recorded))[0]
        self.assertEqual((first.status, first.need), ("existing", recorded))
        denied = preview(need=changed, existing=(recorded,), authorize=lambda n: n.provider != "original")
        self.assertEqual(denied[0].status, "pending")
        self.assertEqual(denied[0].need, replace(changed, day=MON))
        outside = preview(need=changed, existing=(recorded,), in_service=lambda n: n.minutes <= 20)
        self.assertEqual(outside[0].status, "pending")
        conflicting = replace(changed, day=MON)
        with self.assertRaises(ValueError):
            preview(existing=(recorded, conflicting))

    def test_regeneration_suppresses_only_the_same_resident_series_and_date_without_writes(self):
        schedule = GroupSchedule("practice", authorize=lambda *args: True, windows=lambda: ())
        prior = (replace(RESIDENT, day=MON), replace(RESIDENT, day=WED, reference="review"),
                 replace(RESIDENT, day=NEXT, patient="second"), RESIDENT)
        existing = schedule.add_to_rounds("staff", "site", prior)
        rows = preview(existing=existing, skip={MON})
        self.assertEqual([row.status for row in rows], ["existing", "available", "available", "available"])
        self.assertEqual(schedule.demand("staff", "site"), prior)
        generated = [r.need for r in rows if r.status == "available"]
        self.assertEqual([r.status for r in preview(existing=(*prior, *generated))], ["existing"] * 4)
        self.assertEqual(schedule.demand("staff", "site"), prior)
