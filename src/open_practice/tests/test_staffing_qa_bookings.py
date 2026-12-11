from datetime import datetime
from unittest import TestCase

from open_practice.qa_staffing_bookings import local_time, procedure_demand, rehearsal_period
from open_practice.qa_teams import _available_interval
from open_practice.staffing_variance import TimeWindow, compare_staffing
from open_practice.tests.test_staffing_variance import rn_callout_scenario


def bookings():
    slot = {"day": "2026-12-03", "location": "clinic", "slot": "09:10", "visit_type": "procedure-rn-10"}
    return [dict(slot, name="visit-" + suffix * 64) for suffix in ("a", "b")]


class SavedStaffingRehearsalTest(TestCase):
    def test_exact_bookings_drive_callout_and_approved_attendance_gaps(self):
        rows = bookings()
        interval = procedure_demand(rows)
        self.assertEqual(interval.booking_ids, tuple(row["name"] for row in rows))
        self.assertEqual((interval.location, interval.headcount, interval.staff_minutes), ("clinic", 2, 20))
        self.assertEqual((local_time(interval.starts_at), local_time(interval.ends_at)), ("09:10", "09:20"))
        baseline, callout, confirmed, approved, _ = rn_callout_scenario(
            TimeWindow(interval.starts_at, interval.ends_at), interval.location,
        )
        period = rehearsal_period(interval)
        gap, = compare_staffing([interval], baseline, period=period, revisions=(callout,)).revised_gaps
        self.assertEqual((gap.booking_ids, gap.staff_minutes), (interval.booking_ids, 10))
        result = compare_staffing([interval], baseline, period=period, revisions=(callout, confirmed), attendance=approved)
        self.assertEqual(result.revised_gaps, ())
        actual, = result.approved_attendance_gaps
        self.assertEqual((local_time(actual.ends_at), actual.staff_minutes, actual.booking_ids),
                         ("09:12", 2, interval.booking_ids))

    def test_saved_offset_and_canonical_slots_drive_the_same_interval(self):
        first, second = bookings()
        first["slot"] = "09:10-07:00"
        interval = procedure_demand([first, second])
        self.assertEqual(interval.booking_ids, (first["name"], second["name"]))
        self.assertEqual((interval.headcount, interval.staff_minutes), (2, 20))
        self.assertEqual((local_time(interval.starts_at), local_time(interval.ends_at)), ("09:10", "09:20"))
        self.assertEqual((first["slot"], second["slot"]), ("09:10-07:00", "09:10"))

    def test_rejects_missing_duplicate_or_mismatched_bookings(self):
        first, second = bookings()
        for rows in ([first], [first, first], *(
            [first, dict(second, **change)] for change in (
                {"location": "other-clinic"}, {"slot": "09:11"}, {"day": "2026-12-04"}, {"visit_type": "standard"},
            )
        )):
            with self.subTest(rows=rows), self.assertRaises(ValueError):
                procedure_demand(rows)

    def test_teams_uses_the_saved_date_when_free_and_preserves_demand_if_occupied(self):
        interval = procedure_demand(bookings())
        now = datetime.fromisoformat("2026-12-03T15:00:00-07:00")
        exact, _ = _available_interval(interval, [], now)
        self.assertEqual(exact, interval)
        replay, _ = _available_interval(interval, [(interval.starts_at, interval.ends_at)], now)
        self.assertEqual(replay.starts_at.date().isoformat(), "2026-12-02")
        self.assertEqual((local_time(replay.starts_at), local_time(replay.ends_at), replay.booking_ids),
                         ("09:10", "09:20", interval.booking_ids))
