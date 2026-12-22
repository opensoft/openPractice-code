from dataclasses import replace
from datetime import timedelta
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from dated_capacity import better_split, capacity_lines, overflow_route, route_for_day, wednesday_option
from open_practice.patient_portal.workflows import Held
from open_practice.rounds_simulator import Visit
from origins import stop_times
from friday import Coverage, change
from staffing import SECOND
from portal_model import FlutterPortal
from practice import NOW, PRACTICE, ROSTERS, Practice, select_role
from rounds import Planner, RosterForm, WEEK, demand


class DatedCapacityTests(TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.site = Practice(folder.name)
        self.ui = FlutterPortal(self.site)
        self.ui.sign_in("maya")
        self.planner = Planner(self.site, self.site.login("maya"))

    def submit(self, site, weekday=0):
        refs = list(ROSTERS[site][1:])
        self.ui.facility(site)
        RosterForm(self.site, self.ui.session, site).apply(self.ui, refs, save=True)
        RosterForm(self.site, self.ui.session, site).apply(self.ui, refs, save=False, weekday=weekday)

    def test_weekly_totals_count_only_requested_days_and_confirmed_shifts(self):
        self.submit("N1", weekday=2)
        self.submit("N2", weekday=4)

        def summary():
            lines = capacity_lines(self.planner, self.planner.snapshot(), include_weeks=True)
            return [line for line in lines if line.startswith("Week of")]

        weeks = summary()
        self.assertEqual(len(weeks), 3)
        self.assertEqual(weeks[1], "Week of Jan 11 · 6 requested · 90 patient minutes · 3 fit · 3 pending "
                         "(45 patient minutes). 120 provider minutes on requested dates · 30 driving.")
        friday = WEEK + timedelta(days=11)
        change(self.planner, Coverage(friday), 120)
        updated = summary()
        self.assertIn("6 fit · 0 pending (0 patient minutes). 240 provider minutes", updated[1])
        self.assertEqual(updated[::2], weeks[::2])
        change(self.planner, Coverage(friday, provider=SECOND), 60)
        self.assertIn("6 fit · 0 pending (0 patient minutes). 300 provider minutes", summary()[1])
        self.assertNotIn("Weekly coverage", self.ui.render())
        self.assertFalse(self.planner.history())

    def test_weekly_unmet_minutes_use_updated_visit_estimates(self):
        self.submit("N2", weekday=4)
        for index in range(3):
            self.planner.closeout("N2", index, include_return=True)
        lines = capacity_lines(self.planner, self.planner.snapshot(), include_weeks=True)
        self.assertIn("3 pending (66 patient minutes). 0 provider minutes", lines[2])
        self.assertTrue(all("15 min" in row for row in self.planner.weekly_requests()))

    def test_weekly_shortfall_excludes_hypothetical_overflow_and_later_dates(self):
        for site in ROSTERS:
            self.submit(site)
        staff = FlutterPortal(self.site)
        staff.sign_in("maya")
        staff.navigate(staff.planner)
        page = staff.render()
        self.assertIn("Weekly coverage", page)
        self.assertIn("Week of Jan 11", page)
        self.assertIn("6 pending (90 patient minutes)", page)
        self.assertIn("180 provider minutes on requested dates", page)
        self.assertIn("Move from Monday", page)

    def test_stop_windows_count_transitions_and_final_drive_but_leave_buffer(self):
        data = self.planner.snapshot()
        data = replace(data, first=replace(data.first, transition=3))
        visits = [Visit("N1-2", "N1", 15), Visit("N1-3", "N1", 15), Visit("N2-2", "N2", 15)]
        plan = route_for_day(data, WEEK + timedelta(days=7), visits)
        self.assertEqual(plan.order, ("N1", "N2"))
        self.assertEqual(stop_times(plan, data.travel),
                         " Willow Court · 09:15–09:53 UTC · 2 visits · 30 patient minutes."
                         " Oak Terrace · 09:58–10:18 UTC · 1 visit · 15 patient minutes. Finish 10:33 UTC.")
        self.assertEqual(plan.remaining_minutes + plan.buffer_minutes, 180 - 93)

    def test_primary_home_comparison_uses_the_date_budget_and_leaves_the_plan_alone(self):
        self.submit("N1", weekday=2)
        data = self.planner.snapshot()
        lines = capacity_lines(self.planner, data)
        self.assertIn("Start from Provider home · Finish at Provider home", lines[2])
        self.assertIn("3 of 3 dated visits fit · 15 min driving · 40 min free", lines[2])
        self.assertIn("30 driving", lines[2])
        self.assertIn("Willow Court · 09:15–10:05 UTC · 3 visits · 45 patient minutes. Finish 10:20 UTC.", lines[2])
        self.assertIn("Willow Court · 09:06–09:56 UTC · 3 visits · 45 patient minutes. Finish 10:05 UTC.", lines[2])
        self.assertNotIn("Provider home", self.ui.render())
        self.assertFalse(self.planner.history())
        self.assertEqual(len(self.planner.weekly_requests()), 9)
        self.site.home_permissions.clear()
        self.assertNotIn("Provider home", str(capacity_lines(self.planner, data)))
        self.assertNotIn("09:06", str(capacity_lines(self.planner, data)))

    def test_omit_unchanged_south_travel_and_recheck_permission_at_delivery(self):
        self.submit("S1")
        data = self.planner.snapshot()
        self.assertNotIn("Provider home", capacity_lines(self.planner, data)[2])
        self.submit("N1", weekday=2)
        data = self.planner.snapshot()

        def revoke(*_):
            self.site.home_permissions.clear()
            return None

        with patch("dated_capacity.dated_option", side_effect=revoke), self.assertRaises(Held):
            capacity_lines(self.planner, data)

    def test_shorter_drive_can_meet_discharge_without_losing_an_office_visit(self):
        self.submit("N1")
        period = self.site.roster.active_periods(PRACTICE, "group-N1", "N1", ["N1-2"])["N1-2"]
        self.site.roster.discharge("early", period, at=NOW + timedelta(days=7, hours=1, minutes=26))
        line = capacity_lines(self.planner, self.planner.snapshot())[2]
        self.assertIn("Check service dates · N1-2", line)
        self.assertIn("3 of 3 dated visits fit · 15 min driving", line)

    def test_home_can_rescue_a_single_visit_when_the_office_route_misses_discharge(self):
        self.ui.facility("N1")
        for save in (True, False):
            form = RosterForm(self.site, self.ui.session, "N1")
            form.apply(self.ui, ["N1-2"], save=save, weekday=None if save else 0)
        period = self.site.roster.active_periods(PRACTICE, "group-N1", "N1", ["N1-2"])["N1-2"]
        self.site.roster.discharge("short", period, at=NOW + timedelta(days=7, hours=1, minutes=26))
        data = self.planner.snapshot()
        line = capacity_lines(self.planner, data)[2]
        self.assertIn("No feasible primary route", line)
        self.assertIn("1 of 1 dated visits fit · 15 min driving · 130 min free", line)
        self.site.home_permissions.clear()
        self.assertNotIn("Provider home", capacity_lines(self.planner, data)[2])

    def test_one_daily_budget_across_four_sites_and_current_monday_protected(self):
        initial = demand(self.site)
        for site in ROSTERS:
            self.submit(site)
        data = self.planner.snapshot()
        visits = [Visit(ref, site, 15) for site, residents in ROSTERS.items() for ref in residents[1:]]
        current = route_for_day(data, WEEK, visits)
        self.assertTrue({"N1-1", "S1-1"} <= set(current.scheduled))
        self.assertEqual(len(current.scheduled), 6)
        later = route_for_day(data, WEEK + timedelta(days=7), visits)
        self.assertEqual(len(later.scheduled), 6)
        self.assertEqual(later.drive_minutes, 35)
        for route in (current, later):
            self.assertLessEqual(len(route.order), 3)
            used = route.patient_minutes + route.drive_minutes + route.overhead_minutes + route.buffer_minutes
            self.assertEqual(used + route.remaining_minutes, 180)
        lines = capacity_lines(self.planner, data)
        self.assertEqual(len(lines), 4)
        self.assertIn("12 requested · 4 fit · 8 pending", lines[1])
        self.assertIn("12 requested · 6 fit · 6 pending", lines[2])
        self.assertIn("Move from Monday to Wed Jan 13 for review", lines[2])
        self.assertNotIn("Move from Monday", self.ui.render())
        staff = FlutterPortal(self.site)
        staff.sign_in("maya")
        staff.navigate(staff.planner)
        self.assertIn("Move from Monday to Wed Jan 13 for review", staff.render())
        self.assertEqual(len(self.planner.weekly_requests()), 36)
        self.assertEqual(demand(self.site), initial)
        self.assertFalse(self.planner.history())
        self.assertNotIn("Capacity by requested date", self.ui.render())

    def test_wednesday_preserves_requests_and_honors_travel_and_discharge(self):
        data = self.planner.snapshot()
        monday = WEEK + timedelta(days=7)
        booked = [Visit("N1-2", "N1", 15)]
        extra = Visit("N1-3", "N1", 15)
        departures = {"N1-2": None, "N1-3": None}
        option = wednesday_option(data, monday, [*booked, extra], booked, departures)
        self.assertIn("Wed Jan 13 for review · N1-3.", option)
        self.assertIn("30 min driving · 40 min free", option)
        self.assertNotIn("N1-2", option)
        self.assertFalse(wednesday_option(data, monday, booked, booked, departures))
        self.assertFalse(wednesday_option(replace(data, travel={}), monday, [extra], booked, departures))
        departures["N1-3"] = NOW + timedelta(days=9, hours=1, minutes=34)
        self.assertFalse(wednesday_option(data, monday, [extra], booked, departures))
        departures["N1-3"] += timedelta(minutes=1)
        self.assertIn("N1-3", wednesday_option(data, monday, [extra], booked, departures))
        self.assertFalse(wednesday_option(data, monday, [extra], [replace(booked[0], minutes=70)], departures))

    def test_wednesday_still_compares_when_the_monday_office_route_cannot_run(self):
        self.submit("N2")
        data = self.planner.snapshot()
        monday = data.baseline[0]
        contacts = tuple(replace(v, minutes=100 if v.site in monday else 5) for v in data.visits)
        data = replace(data, visits=contacts)
        with patch.object(self.planner, "snapshot", return_value=data):
            line = capacity_lines(self.planner, data)[1]
        self.assertIn("No feasible primary route from the office", line)
        self.assertIn("Move from Monday to Wed Jan 06 for review · N2-2", line)
        self.assertIn("River Grove", line.split("Move from Monday")[1])
        self.assertEqual(len(self.planner.weekly_requests()), 9)

    def test_wednesday_protects_existing_contacts_before_comparing_routes(self):
        data = self.planner.snapshot()
        day = WEEK + timedelta(days=7)
        booked = [Visit("S1-4", "S1", 15)]
        extras = [Visit("N2-2", "N2", 15), Visit("N2-3", "N2", 15)]
        option = wednesday_option(data, day, extras, booked, {v.id: None for v in booked + extras})
        self.assertIn("for review · N2-2.", option)
        self.assertIn("60 min driving · 5 min free", option)
        self.assertIn("Pine House", option)
        booked = extras
        extras = [Visit(f"N1-{i}", "N1", 15) for i in range(2, 5)]
        ends = {v.id: None for v in booked + extras}
        option = wednesday_option(data, day, extras, booked, ends)
        self.assertIn("for review · N1-2, N1-3.", option)
        self.assertIn("Oak Terrace", option)
        self.assertEqual(option, wednesday_option(data, day, extras[::-1], booked[::-1], ends))

    def test_independent_second_route_uses_only_eligible_overflow(self):
        for site in ROSTERS:
            self.submit(site)
        data = self.planner.snapshot()
        visits = [Visit(r, s, 15) for s, refs in ROSTERS.items() for r in refs[1:]]
        for day in (WEEK, WEEK + timedelta(days=7)):
            first = route_for_day(data, day, visits)
            extra = overflow_route(data, day, visits, first, {})
            self.assertFalse(set(first.scheduled) & set(extra.scheduled))
            self.assertNotIn("S2", extra.order)
            self.assertLessEqual(len(extra.order), 3)
            self.assertTrue(set(extra.scheduled) <= {v.id for v in visits})
            total = extra.drive_minutes + extra.overhead_minutes + extra.patient_minutes + extra.buffer_minutes
            self.assertEqual(total + extra.remaining_minutes, 180)
            self.assertGreaterEqual(extra.drive_minutes, 30)
        lines = capacity_lines(self.planner, data)
        self.assertIn("Dr. Vale could cover", lines[1])
        self.assertIn("Still pending", lines[2])
        self.assertEqual(len(self.planner.weekly_requests()), 36)
        self.assertFalse(self.planner.history())

    def test_keep_all_six_visits_and_avoid_a_cross_town_trip(self):
        for site in ("N1", "N2", "S1"):
            self.ui.facility(site)
            people = list(ROSTERS[site][1:3])
            RosterForm(self.site, self.ui.session, site).apply(self.ui, people, save=True)
            RosterForm(self.site, self.ui.session, site).apply(self.ui, people, save=False, weekday=0)
        data = self.planner.snapshot()
        line = capacity_lines(self.planner, data)[2]
        self.assertIn("All dated requests would fit.", line)
        self.assertIn("Same visits · 30 minutes less driving across both routes (95 to 65).", line)
        self.assertIn("Willow Court → Oak Terrace", line)
        self.assertEqual(len(self.planner.weekly_requests()), 18)
        self.assertFalse(self.planner.history())
        self.assertNotIn("less driving across both routes", self.ui.render())

    def test_savings_must_retain_each_visit_and_improve_on_both_routes_combined(self):
        data = self.planner.snapshot()
        day = WEEK + timedelta(days=7)
        visits = [Visit(f"{site}-{i}", site, 15) for site in ("N1", "N2", "S1") for i in (2, 3)]
        first = route_for_day(data, day, visits)
        second = overflow_route(data, day, visits, first, {})
        _, a, b = better_split(data, day, visits, {}, 6, baseline=(first, second))
        self.assertEqual(set(a.scheduled + b.scheduled), {v.id for v in visits})
        self.assertIsNone(better_split(data, day, visits, {}, 6, baseline=(a, b)))
        different = [*visits[:-1], Visit("S1-4", "S1", 15)]
        self.assertIsNone(better_split(data, day, different, {}, 6, baseline=(first, second)))

    def test_flexible_site_split_keeps_coverage_at_restricted_site(self):
        for site in ROSTERS:
            self.submit(site)
        data = self.planner.snapshot()
        visits = [Visit(r, s, 15) for s, refs in ROSTERS.items() for r in refs[1:]]
        day = WEEK + timedelta(days=7)
        count, first, second = better_split(data, day, visits, {}, 9)
        self.assertEqual(count, 12)
        self.assertEqual(first.order, ("S1", "S2"))
        self.assertEqual(second.order, ("N1", "N2"))
        self.assertEqual(first.drive_minutes + second.drive_minutes, 70)
        self.assertFalse(set(first.scheduled) & set(second.scheduled))
        self.assertEqual(set(first.scheduled + second.scheduled), {v.id for v in visits})
        self.assertIsNone(better_split(data, day, visits, {}, 12))
        self.assertIsNone(better_split(data, day + timedelta(days=4), visits, {}, 0))
        self.assertIsNone(better_split(data, day, visits, {"S2-2": 34}, 11))
        self.assertIn("If routes can change · 12 of 12 dated visits fit.", capacity_lines(self.planner, data)[2])
        _, current, other = better_split(data, WEEK, visits, {}, 0)
        self.assertTrue({"N1-1", "S1-1"} <= set(current.scheduled))
        self.assertFalse(set(current.scheduled) & set(other.scheduled))

    def test_overloaded_primary_keeps_its_work_and_does_not_hide_independent_shift(self):
        for site in ("N1", "S1"):
            self.ui.facility(site)
            RosterForm(self.site, self.ui.session, site).apply(self.ui, list(ROSTERS[site][1:]), save=False)
        before = demand(self.site)
        self.submit("N2")
        data = self.planner.snapshot()
        lines = capacity_lines(self.planner, data)
        self.assertIn("No feasible primary route", lines[1])
        self.assertIn("Dr. Vale could cover 3 more", lines[1])
        self.assertIn("85 free", lines[1])
        self.assertEqual(before, demand(self.site))
        self.assertEqual(len(self.planner.weekly_requests()), 9)

    def test_second_route_respects_discharge_and_missing_return(self):
        data = self.planner.snapshot()
        first = route_for_day(data, WEEK, [])
        visit = Visit("N2-2", "N2", 15)
        self.assertIsNone(overflow_route(data, WEEK, [visit], first, {"N2-2": 34}))
        self.assertEqual(overflow_route(data, WEEK, [visit], first, {"N2-2": 35}).scheduled, ("N2-2",))
        travel = {leg: m for leg, m in data.travel.items() if leg != ("N2", "office")}
        self.assertIsNone(overflow_route(replace(data, travel=travel), WEEK, [visit], first, {}))
        self.assertIsNone(overflow_route(data, WEEK, [Visit("S2-2", "S2", 15)], first, {}))
        self.assertIsNone(overflow_route(data, WEEK + timedelta(days=4), [visit], first, {}))

    def test_equal_deadlines_are_independent_of_roster_order(self):
        for i in range(3):
            self.planner.closeout("N1", i, include_return=True)
        data = self.planner.snapshot()
        visits = [Visit(f"{site}-{number}", site, minutes)
                  for site, minutes in (("N1", 22), ("S1", 15)) for number in (2, 3)]
        plan = route_for_day(data, WEEK, visits)
        self.assertEqual(set(plan.scheduled), {"N1-1", "S1-1", "N1-2", "S1-2", "S1-3"})
        self.assertEqual(plan.remaining_minutes, 6)
        self.assertEqual(plan, route_for_day(data, WEEK, visits[::-1]))
        self.assertEqual(plan.drive_minutes, 57)

    def test_updated_estimates_and_unconfirmed_fridays(self):
        self.submit("N2")
        self.submit("S2", weekday=4)
        initial = self.planner.snapshot()
        for i in range(3):
            self.planner.closeout("N2", i, include_return=True)
        with self.assertRaises(Held):
            capacity_lines(self.planner, initial)
        lines = capacity_lines(self.planner, self.planner.snapshot())
        self.assertEqual(sum("All pending on-demand" in line for line in lines), 3)
        self.assertIn("66 patient minutes, 30 driving, 8 setup", lines[3])
        self.assertEqual(len(self.planner.weekly_requests()), 18)
        self.assertTrue(all("15 min" in line for line in self.planner.weekly_requests()))

    def test_unknown_travel_and_authority_loss(self):
        self.submit("N1")
        data = self.planner.snapshot()
        visits = [Visit("N1-2", "N1", 15)]
        self.assertIsNone(route_for_day(replace(data, travel={}), WEEK, visits))
        select_role(self.planner.session, "facility", "N1")
        with self.assertRaises(PermissionError):
            capacity_lines(self.planner, data)

    def test_discharge_at_contact_end_does_not_require_a_full_morning(self):
        self.submit("N2")
        scope = PRACTICE, "group-N2", "N2"
        periods = self.site.roster.active_periods(*scope, ("N2-3", "N2-4"))
        for ref, minute in (("N2-3", 35), ("N2-4", 50)):
            period = periods[ref]
            at = period.start + timedelta(days=7, hours=1, minutes=minute)
            self.site.roster.discharge(ref, period, at=at)
        lines = capacity_lines(self.planner, self.planner.snapshot())
        self.assertIn("3 requested · 3 fit · 0 pending", lines[2])
        self.assertIn("Dated visits that fit · N2-3, N2-4, N2-2", lines[2])

    def test_early_discharge_and_late_roster_change(self):
        self.submit("N2")
        scope = PRACTICE, "group-N2", "N2"
        period = self.site.roster.active_periods(*scope, ("N2-3",))["N2-3"]
        self.site.roster.discharge("short", period, at=period.start + timedelta(days=7, hours=1, minutes=34))
        lines = capacity_lines(self.planner, self.planner.snapshot())
        self.assertIn("3 requested · 2 fit · 1 pending", lines[2])
        self.assertIn("Check service dates · N2-3", lines[2])
        original = self.site.forecast

        def changed(site, residents):
            period = self.site.roster.active_periods(*scope, ("N2-4",))["N2-4"]
            self.site.roster.discharge("late", period, at=period.start + timedelta(days=1))
            return original(site, residents)

        self.site.forecast = changed
        with self.assertRaises(Held):
            capacity_lines(self.planner, self.planner.snapshot())
