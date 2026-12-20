"""Synthetic weekly capacity examples with one site's visible demand."""

from dataclasses import replace
from datetime import date, timedelta
from unittest import TestCase

from open_practice.group_scheduling import GroupSchedule, Need, Segment
from open_practice.weekly_capacity import Shift, split_week
from open_practice.recurring_rounds import Pattern, preview_recurring


MON = date(2027, 1, 4)
WED = MON + timedelta(days=2)
FRI = MON + timedelta(days=4)
FIXED = Shift(Segment(MON, "doc", 180, start=540), 20, 25, setup=10, committed=85, buffer=10)
FLEX = Shift(Segment(WED, "doc", 120, "flexible", start=540), 15, 20, setup=10, committed=50, buffer=10)
CALL = Shift(Segment(FRI, "doc", 90, "on-demand", start=540), 20, 20, setup=10, buffer=10)
WEEK = (FIXED, FLEX, CALL)
NEEDS = tuple(Need(f"resident-{i}", "review", 15 if i < 5 else None) for i in range(1, 6))


def preview(needs=NEEDS, shifts=WEEK, **checks):
    checks.setdefault("authorize", lambda n, window: True)
    checks.setdefault("in_service", lambda n, window: True)
    return split_week(needs, shifts, **checks)


class WeeklyCapacityTests(TestCase):
    def test_real_scoped_demand_spans_week_with_no_writes_or_automatic_extension(self):
        schedule = GroupSchedule("practice", authorize=lambda *args: True, windows=lambda: ())
        schedule.add_to_rounds("staff", "other", [Need("visitor", "review", 15)])
        schedule.add_to_rounds("staff", "site", NEEDS)
        requests = schedule.demand("staff", "site")
        week = preview(requests, reversed(WEEK))
        self.assertEqual([a.shift for a in week.rows], list(WEEK))
        self.assertEqual([a.assigned for a in week.rows], [NEEDS[:2], NEEDS[2:3], ()])
        self.assertEqual([a.used for a in week.rows], [30, 15, 0])
        self.assertEqual([a.remaining for a in week.rows], [0, 0, 0])
        self.assertEqual([p.need for p in week.pending], list(NEEDS[3:]))
        self.assertIn("confirmation", week.pending[0].reason)
        self.assertIn("duration", week.pending[1].reason)
        approved = replace(CALL, window=replace(CALL.window, confirmed=True))
        after = preview(requests, (FIXED, FLEX, approved))
        self.assertEqual(after.rows[:2], week.rows[:2])
        self.assertEqual(after.rows[2].assigned, NEEDS[3:4])
        self.assertEqual(after.rows[2].remaining, 15)
        self.assertEqual(after.pending, week.pending[1:])
        self.assertEqual(schedule.demand("staff", "site"), NEEDS)
        self.assertEqual(preview(requests), week)

    def test_directional_travel_and_overhead_reduce_capacity_once_per_shift(self):
        self.assertEqual((FIXED.patient_start, FIXED.usable), (655, 30))
        self.assertEqual((FLEX.patient_start, FLEX.usable), (615, 15))
        self.assertEqual((CALL.net_minutes, CALL.usable), (30, 0))
        for field in ("inbound", "outbound", "setup", "buffer", "committed"):
            extra = replace(FIXED, **{field: getattr(FIXED, field) + 1})
            self.assertEqual(extra.usable, 29)
        full = replace(FIXED, committed=180)
        self.assertEqual(full.usable, 0)
        result = preview(NEEDS[:1], [full])
        self.assertEqual(result.rows[0].assigned, ())
        self.assertIn("approved slot", result.pending[0].reason)

    def test_scarce_large_slot_is_preserved_for_request_that_cannot_fit_wednesday(self):
        large = Need("second", "review", 30)
        result = preview([NEEDS[0], large])
        self.assertEqual(result.rows[0].assigned, (large,))
        self.assertEqual(result.rows[1].assigned, NEEDS[:1])
        self.assertEqual(result.pending, ())

    def test_remainder_cannot_extend_a_flexible_window(self):
        first = Need("a", "review", 10)
        overflow = Need("b", "review", 10)
        result = preview([first, overflow], [FLEX])
        self.assertEqual(result.rows[0].assigned, (first,))
        self.assertEqual(result.rows[0].remaining, 5)
        self.assertEqual(result.pending[0].need, overflow)
        self.assertIn("approved slot", result.pending[0].reason)

    def test_dated_provider_requirements_are_never_relaxed_and_long_visits_never_split(self):
        long_visit = Need("a", "long", 45)
        wednesday = Need("b", "short", 15, WED, "doc")
        unavailable = Need("c", "short", 15, MON, "other")
        friday = Need("d", "short", 10, FRI)
        result = preview([long_visit, wednesday, unavailable, friday])
        self.assertEqual([a.assigned for a in result.rows], [(), (wednesday,), ()])
        self.assertEqual([p.need for p in result.pending], [long_visit, unavailable, friday])
        self.assertIn("provider", result.pending[1].reason)
        self.assertIn("confirmation", result.pending[2].reason)

    def test_whole_gross_window_must_be_authorized_and_covered_by_service(self):
        def authorized(need, window):
            if need == NEEDS[0]:
                return window.start + window.minutes <= 719
            return 1 if need == NEEDS[1] else True

        def serves(need, window):
            self.assertNotEqual(need, NEEDS[1])
            return need != NEEDS[2] or window.start >= 550

        result = preview(NEEDS[:4], authorize=authorized, in_service=serves)
        self.assertEqual(result.rows[0].assigned, NEEDS[3:4])
        self.assertEqual(result.rows[1].assigned, NEEDS[:1])
        self.assertIn("permission", result.pending[0].reason)
        self.assertIn("service", result.pending[1].reason)

    def test_grant_lost_during_service_lookup_cannot_return_a_proposed_assignment(self):
        permitted = {NEEDS[0]}

        def check_service(need, window):
            permitted.discard(need)
            return True

        with self.assertRaises(PermissionError):
            preview(NEEDS[:1], [FIXED], authorize=lambda n, w: n in permitted, in_service=check_service)

    def test_only_net_minutes_pass_to_recurring_rounds(self):
        usable = FIXED.patient_segment()
        self.assertEqual((usable.start, usable.minutes), (655, 30))
        friday = CALL.patient_segment()
        self.assertEqual((CALL.usable, friday.minutes, friday.confirmed), (0, 30, False))
        for minutes, reason in ((15, "confirmation"), (45, "enough time")):
            row, = preview_recurring(Need("a", "review", minutes), Pattern(FRI, (4,), count=1),
                                     [friday], authorize=lambda n: True, in_service=lambda n: True)
            self.assertEqual(row.status, "pending")
            self.assertIn(reason, row.reason)
        result = preview_recurring(Need("a", "therapy", 45), Pattern(MON, (0,), count=1),
                                   [usable], authorize=lambda n: True, in_service=lambda n: True)
        self.assertEqual(result[0].status, "pending")

    def test_packing_retry_fits_all_visits_without_displacing_a_short_visit(self):
        needs = [Need(str(i), "review", m) for i, m in enumerate((10, 10, 20, 20))]
        second = replace(FIXED, window=replace(FIXED.window, day=WED))
        result = preview(needs, [FIXED, second])
        self.assertFalse(result.pending)
        self.assertEqual([a.used for a in result.rows], [30, 30])
        self.assertCountEqual([n for row in result.rows for n in row.assigned], needs)

    def test_transfer_while_checking_another_resident_requires_a_refresh(self):
        active = set(NEEDS[:2])

        def service(need, window):
            if need == NEEDS[1]:
                active.discard(NEEDS[0])
            return need in active

        with self.assertRaises(PermissionError):
            preview(NEEDS[:2], [FIXED], in_service=service)

    def test_independent_requests_do_not_double_book_a_resident_across_providers(self):
        first = Need("a", "review", 30, MON, "doc")
        second = Need("a", "therapy", 30, MON, "other")
        third = Need("b", "review", 30, MON, "other")
        parallel = Shift(Segment(MON, "other", 60, start=655), 0, 0)
        result = preview([first, first, second, third], [FIXED, parallel])
        self.assertEqual(result.rows[0].assigned, (first,))
        self.assertEqual(result.rows[1].assigned, (third, second))
        self.assertEqual(result.pending, ())
        without_filler = preview([first, second], [FIXED, parallel])
        self.assertEqual(without_filler.rows[1].assigned, (second,))
        self.assertEqual(without_filler.rows[1].starts, (685,))
        self.assertFalse(without_filler.pending)
        short = replace(parallel, window=replace(parallel.window, minutes=30))
        blocked = preview([first, second], [FIXED, short])
        self.assertEqual(blocked.pending[0].need, second)

    def test_invalid_allowances_conflicting_requests_and_overlapping_trips_fail_closed(self):
        for value in (-1, 1.5, True, None, 1441):
            with self.assertRaises(ValueError):
                replace(FIXED, outbound=value)
        conflict = replace(NEEDS[0], minutes=10)
        with self.assertRaises(ValueError):
            preview([conflict, NEEDS[0]])
        overlaps_drive_only = Shift(Segment(MON, "doc", 30, start=700), 0, 0)
        with self.assertRaises(ValueError):
            preview(shifts=[FIXED, overlaps_drive_only])
        following = replace(FIXED, window=replace(FIXED.window, day=MON + timedelta(days=7)))
        with self.assertRaises(ValueError):
            preview(shifts=[FIXED, following])
        self.assertEqual(len(preview(shifts=[]).pending), len(NEEDS))
