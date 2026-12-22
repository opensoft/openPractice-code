from datetime import timedelta
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

import friday

from dated_capacity import FridayPlan, capacity_lines, friday_option, staffing_option
from open_practice.rounds_simulator import Visit
from friday import Coverage, DATES, change, choices, shifts
from open_practice.patient_portal.workflows import Held
from portal_model import FlutterPortal
from practice import NOW, PRACTICE, Practice, select_role
from rounds import Planner, RosterForm, demand
from staffing import SECOND


class FridayTests(TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = folder.name
        self.site = Practice(self.path)
        self.ui = FlutterPortal(self.site)
        self.ui.sign_in("maya")
        self.ui.facility("N1")
        self.planner = Planner(self.site, self.site.login("maya"))
        refs = ["N1-2", "N1-3", "N1-4"]
        self.form().apply(self.ui, refs, save=True)
        self.form().apply(self.ui, refs, save=False, weekday=4)
        self.day = DATES[0]

    def form(self):
        return RosterForm(self.site, self.ui.session, "N1")

    def summary(self):
        return capacity_lines(self.planner, self.planner.snapshot())

    def test_later_four_week_requests_can_receive_independent_coverage(self):
        self.ui.facility("N2")
        refs = ["N2-2"]
        RosterForm(self.site, self.ui.session, "N2").apply(self.ui, refs, save=True)
        form = RosterForm(self.site, self.ui.session, "N2")
        dict(form.choices(self.ui))["Every 4 weeks · Fri Jan 08, Fri Feb 05, Fri Mar 05"](refs)
        feb, mar = (r.day for r in RosterForm(self.site, self.ui.session, "N2").weekly[1:])
        change(self.planner, Coverage(mar), 120)
        self.assertEqual(shifts(self.planner)[feb].minutes, 0)
        self.assertEqual(shifts(self.planner)[mar].minutes, 120)
        self.assertIn("Fri Feb 05 · 1 requested · All pending on-demand", self.summary()[-2])
        self.assertIn("Fri Mar 05 · 1 requested · 1 fit · 0 pending", self.summary()[-1])

    def suggestion(self):
        proposals = []
        capacity_lines(self.planner, self.planner.snapshot(), proposals=proposals)
        return proposals[0]

    def two_provider_suggestion(self):
        self.ui.facility("N2")
        for save in (True, False):
            form = RosterForm(self.site, self.ui.session, "N2")
            form.apply(self.ui, ["N2-2", "N2-3", "N2-4"], save=save, weekday=None if save else 4)
        choice = self.suggestion()
        self.assertEqual(len(choice.active), 2)
        return choice

    def test_confirm_suggested_team_for_one_day_only(self):
        choice = self.two_provider_suggestion()
        requests = self.planner.weekly_requests()
        choice.confirm(self.planner)
        with self.assertRaises(Held):
            choice.confirm(self.planner)
        restored = Practice(self.path)
        self.planner = Planner(restored, restored.login("maya"))
        self.assertIn("6 requested · 6 fit · 0 pending", self.summary()[1])
        for shift in choice.active:
            saved = shifts(self.planner, shift.provider)
            self.assertEqual(saved[self.day].minutes, shift.minutes)
            self.assertEqual(saved[DATES[1]].minutes, 0)
        self.assertEqual(self.planner.weekly_requests(), requests)

    def test_switching_roles_invalidates_the_team_action(self):
        choice = self.two_provider_suggestion()
        select_role(self.planner.session, "facility", "N1")
        with self.assertRaises(PermissionError):
            choice.confirm(self.planner)
        with self.site.connection() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM friday_coverage").fetchone()[0], 0)

    def test_ignored_second_shift_rolls_back_first(self):
        choice = self.two_provider_suggestion()
        with self.site.connection() as db:
            db.execute("CREATE TRIGGER ignore_second BEFORE INSERT ON friday_coverage "
                       "WHEN (SELECT COUNT(*) FROM friday_coverage) > 0 BEGIN SELECT RAISE(IGNORE); END")
        with self.assertRaises(Held):
            choice.confirm(self.planner)
        self.assertEqual(shifts(self.planner)[self.day].minutes, 0)
        self.assertEqual(shifts(self.planner, SECOND)[self.day].minutes, 0)

    def test_later_write_corrupting_first_shift_rolls_back_both(self):
        choice = self.two_provider_suggestion()
        with self.site.connection() as db:
            db.execute("CREATE TRIGGER alter_first AFTER INSERT ON friday_coverage "
                       "WHEN NEW.provider='Dr. Vale' BEGIN "
                       "UPDATE friday_coverage SET minutes=0 WHERE provider='Dr. Choi'; END")
        with self.assertRaises(Held):
            choice.confirm(self.planner)
        with self.site.connection() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM friday_coverage").fetchone()[0], 0)

    def test_confirmation_rechecks_changed_coverage_and_requests(self):
        original = self.suggestion()
        change(self.planner, Coverage(self.day), 60)
        with self.assertRaises(Held):
            original.confirm(self.planner)
        updated = self.suggestion()
        form = self.form()
        self.ui.withdraw_request(form, form.weekly[0])
        with self.assertRaises(Held):
            updated.confirm(self.planner)
        self.assertEqual(shifts(self.planner)[self.day].minutes, 60)

    def test_independent_routes_count_each_resident_once_and_survive_restart(self):
        self.ui.facility("N2")
        refs = ["N2-2", "N2-3", "N2-4"]
        for save in (True, False):
            form = RosterForm(self.site, self.ui.session, "N2")
            form.apply(self.ui, refs, save=save, weekday=None if save else 4)
        change(self.planner, Coverage(self.day), 120)
        first = self.summary()
        self.assertIn("4 fit · 2 pending", first[1])
        change(self.planner, Coverage(self.day, provider=SECOND), 120)
        restored = Practice(self.path)
        self.planner = Planner(restored, restored.login("maya"))
        both = self.summary()
        self.assertEqual(first[2:], both[2:])
        self.assertIn("6 requested · 6 fit · 0 pending", both[1])
        self.assertEqual(both[1].count("minutes confirmed"), 2)
        self.assertEqual(both[1].count("buffer"), 2)
        # Taking four visits first would make both clinicians drive to Oak Terrace.
        self.assertEqual(both[1].count("30 driving"), 2)
        self.assertIn("Willow Court · N1-2, N1-3, N1-4.", both[1])
        self.assertIn("Oak Terrace · N2-2, N2-3, N2-4.", both[1])
        for ref in refs + ["N1-2", "N1-3", "N1-4"]:
            self.assertEqual(both[1].count(ref), 1)
        change(self.planner, shifts(self.planner, SECOND)[self.day], 0)
        self.assertEqual(self.summary(), first)
        self.assertEqual(len(self.planner.weekly_requests()), 18)

    def test_send_second_clinician_to_willow_so_primary_can_cover_river_grove(self):
        self.ui.facility("S2")
        for save in (True, False):
            form = RosterForm(self.site, self.ui.session, "S2")
            form.apply(self.ui, ["S2-2", "S2-3", "S2-4"], save=save, weekday=None if save else 4)
        change(self.planner, Coverage(self.day), 120)
        change(self.planner, Coverage(self.day, provider=SECOND), 120)
        line = self.summary()[1]
        self.assertIn("6 requested · 6 fit · 0 pending", line)
        self.assertIn("Dr. Vale · 120 minutes confirmed · Willow Court · N1-2, N1-3, N1-4.", line)
        self.assertIn("Dr. Choi · 120 minutes confirmed · River Grove · S2-2, S2-3, S2-4.", line)
        self.assertEqual(line.count("25 free."), 2)
        change(self.planner, shifts(self.planner, SECOND)[self.day], 60)
        self.assertIn("6 requested · 3 fit · 3 pending", self.summary()[1])

    def test_secondary_can_cover_alone_but_cannot_take_a_restricted_site(self):
        self.ui.facility("S2")
        for save in (True, False):
            form = RosterForm(self.site, self.ui.session, "S2")
            form.apply(self.ui, ["S2-2"], save=save, weekday=None if save else 4)
        original = Coverage(self.day, provider=SECOND)
        change(self.planner, original, 120)
        line = self.summary()[1]
        self.assertIn("4 requested · 3 fit · 1 pending", line)
        self.assertIn("Still pending · S2-2", line)
        self.assertNotIn("River Grove", line)
        self.assertEqual(shifts(self.planner)[self.day], Coverage(self.day))
        with self.assertRaises(Held):
            change(self.planner, original, 60)
        self.ui.facility("N1")
        for row in self.form().weekly:
            if row.day == self.day:
                self.ui.withdraw_request(self.form(), row)
        current = shifts(self.planner, SECOND)[self.day]
        with self.assertRaises(Held):
            change(self.planner, current, 60)
        self.assertNotIn("Confirm 60 min · Jan 08 · Dr. Vale", str(list(choices(self.planner))))
        change(self.planner, current, 0)

    def test_home_comparison_uses_only_the_confirmed_shift_and_keeps_office_counts(self):
        self.assertNotIn("Provider home", str(self.summary()))
        change(self.planner, Coverage(self.day), 60)
        line = self.summary()[1]
        self.assertIn("0 fit · 3 pending", line)
        self.assertIn("Start from Provider home · Finish at Provider home", line)
        self.assertIn("1 of 3 dated visits fit · 15 min driving · 10 min free", line)
        self.assertIn("Finish 09:35 UTC", line)
        self.assertEqual(len(self.planner.weekly_requests()), 9)
        change(self.planner, shifts(self.planner)[self.day], 120)
        self.assertIn("3 of 3 dated visits fit · 15 min driving · 40 min free", self.summary()[1])
        with patch.dict("origins._HOME", {}, clear=True):
            self.assertNotIn("Provider home", self.summary()[1])
        self.site.home_permissions.clear()
        self.assertNotIn("Provider home", self.summary()[1])

    def test_no_private_comparison_for_relief_or_shared_friday(self):
        change(self.planner, Coverage(self.day, provider=SECOND), 120)
        self.assertNotIn("Provider home", self.summary()[1])
        change(self.planner, Coverage(self.day), 120)
        self.assertNotIn("Provider home", self.summary()[1])

    def test_wednesday_overflow_needs_confirmed_shifts_and_keeps_friday_residents(self):
        data = self.planner.snapshot()
        booked = [Visit(f"N1-{i}", "N1", 15) for i in range(2, 5)]
        extra = [Visit(f"N2-{i}", "N2", 15) for i in range(2, 5)]
        ends = {v.id: None for v in booked + extra}

        def preview(*shifts):
            return friday_option(data, self.day, shifts, [*extra, *booked], booked, ends)

        first = Coverage(self.day, 120)
        second = Coverage(self.day, 120, provider=SECOND)
        self.assertFalse(preview(Coverage(self.day), Coverage(DATES[1], 120)))
        self.assertFalse(preview(Coverage(self.day, 60)))
        single = preview(first)
        self.assertIn("for review · N2-2.", single)
        self.assertIn("Still pending · N2-3, N2-4.", single)
        self.assertEqual(single, friday_option(data, self.day, [first], extra[::-1], booked, ends))
        both = preview(first, second)
        self.assertIn("for review · N2-2, N2-3, N2-4.", both)
        self.assertIn("All 3 Friday requests retained", both)
        self.assertIn("6 considered · 6 fit · 0 pending", both)
        ends["N2-2"] = NOW + timedelta(days=4, hours=1, minutes=25)
        self.assertIn("for review · N2-3, N2-4.", preview(first, second))
        self.assertFalse(friday_option(data, self.day, [second], [Visit("S2-3", "S2", 15)], [], {"S2-3": None}))

    def test_competing_cutoffs_do_not_hide_a_move_that_keeps_every_friday_visit(self):
        booked = [Visit("N1-4", "N1", 15), Visit("N2-2", "N2", 15), Visit("N2-3", "N2", 15)]
        extra = [Visit("N1-2", "N1", 15), Visit("N2-4", "N2", 15)]
        start = NOW + timedelta(days=4, hours=1)
        ends = {"N1-2": start + timedelta(minutes=35), "N1-4": start + timedelta(minutes=55),
                "N2-4": start + timedelta(minutes=75), "N2-2": None, "N2-3": None}
        shift = Coverage(self.day, 120)
        preview = friday_option(self.planner.snapshot(), self.day, [shift], extra, booked, ends)
        self.assertIn("for review · N1-2.", preview)
        self.assertIn("All 3 Friday requests retained", preview)
        self.assertIn("Still pending · N2-4.", preview)
        self.assertEqual(preview, friday_option(self.planner.snapshot(), self.day, [shift], extra[::-1], booked, ends))

    def test_wednesday_option_tracks_coverage_changes_and_leaves_requests_alone(self):
        self.ui.facility("N2")
        refs = ["N2-2", "N2-3", "N2-4"]
        for save in (True, False):
            form = RosterForm(self.site, self.ui.session, "N2")
            form.apply(self.ui, refs, save=save, weekday=None if save else 2)
        before = self.planner.weekly_requests()
        self.assertNotIn("Move from Wednesday", str(self.summary()))
        change(self.planner, Coverage(self.day), 120)
        change(self.planner, Coverage(self.day, provider=SECOND), 120)
        self.assertIn("Move from Wednesday to Fri Jan 08 for review", self.summary()[1])
        self.assertNotIn("Move from Wednesday", self.ui.render())
        for provider in (SECOND, Coverage(self.day).provider):
            change(self.planner, shifts(self.planner, provider)[self.day], 0)
        self.assertNotIn("Move from Wednesday", str(self.summary()))
        self.assertEqual(before, self.planner.weekly_requests())

    def test_unlisted_clinician_is_rejected(self):
        with self.assertRaises(Held):
            change(self.planner, Coverage(self.day, provider="Unknown"), 120)
        self.assertIn("All pending on-demand", self.summary()[1])

    def test_departure_after_friday_shift_does_not_displace_a_visit(self):
        self.ui.facility("N2")
        refs = ["N2-2", "N2-3", "N2-4"]
        for save in (True, False):
            form = RosterForm(self.site, self.ui.session, "N2")
            form.apply(self.ui, refs, save=save, weekday=None if save else 4)
        change(self.planner, Coverage(self.day), 120)
        before = self.summary()[1]
        self.assertIn("N1-2, N1-3, N1-4, N2-2.", before)
        periods = self.site.roster.active_periods(PRACTICE, "group-N2", "N2", refs)
        self.site.roster.discharge("after", periods["N2-2"], at=NOW + timedelta(days=4, hours=3, minutes=30))
        self.assertEqual(self.summary()[1], before)
        early = self.site.roster.active_periods(PRACTICE, "group-N1", "N1", ("N1-2",))["N1-2"]
        self.site.roster.discharge("early", early, at=NOW + timedelta(days=4, hours=1, minutes=34))
        self.assertIn("N1-2", self.summary()[1].split("Still pending · ")[1])

    def test_staffing_option_is_a_preview_and_counts_only_confirmed_coverage_in_totals(self):
        before = self.planner.weekly_requests()
        data = self.planner.snapshot()
        lines = capacity_lines(self.planner, data, include_weeks=True)
        self.assertIn("3 pending (45 patient minutes). 0 provider minutes", lines[2])
        self.assertIn("Friday staffing option · Dr. Choi 120 min · 120 extra provider minutes", lines[-1])
        self.assertIn("3 of 3 fit · 0 pending · 30 minutes driving", lines[-1])
        self.assertEqual(shifts(self.planner)[self.day], Coverage(self.day))
        self.assertNotIn("Friday staffing option", self.ui.render())
        change(self.planner, Coverage(self.day), 60)
        self.assertIn("60 extra provider minutes", self.summary()[1])
        change(self.planner, shifts(self.planner)[self.day], 120)
        self.assertNotIn("Friday staffing option", self.summary()[1])
        self.assertEqual(self.planner.weekly_requests(), before)

    def test_reject_extension_when_the_default_route_would_drop_a_previously_fitted_visit(self):
        current = [Coverage(self.day, 60)]
        visits = [Visit(f"N1-{i}", "N1", 15) for i in (2, 3, 4)]
        faster = FridayPlan(frozenset({"N1-2"}), 20, "faster")
        slower = FridayPlan(frozenset({"N1-3"}), 30, "slower")
        with patch("dated_capacity._friday_plans", return_value=[faster, slower]):
            preview = staffing_option(self.planner.snapshot(), current, visits, {}, {"N1-3", "N1-4"})
        self.assertIn("No additional visits", preview)

    def test_staffing_preserves_fitted_visits_and_respects_eligibility_and_cutoffs(self):
        data = self.planner.snapshot()
        current = [Coverage(self.day, 120), Coverage(self.day, provider=SECOND)]
        visits = [Visit(f"{site}-{i}", site, 15) for site in ("S2", "N1") for i in (2, 3, 4)]
        pending = {"N1-2", "N1-3", "N1-4"}
        line = staffing_option(data, current, visits, {}, pending)
        self.assertIn("Dr. Choi 120 min, Dr. Vale 120 min · 120 extra provider minutes", line)
        self.assertIn("6 of 6 fit · 0 pending", line)
        self.assertIn("5 of 6 fit · 1 pending", staffing_option(data, current, visits, {"N1-2": 10}, pending))
        self.assertIn("No additional visits", staffing_option(data, current, visits, {"S2-2": 10}, pending))
        unconfirmed = [Coverage(self.day, provider=SECOND)]
        unavailable = staffing_option(data, unconfirmed, visits[:3], {}, {"S2-2", "S2-3", "S2-4"})
        self.assertIn("No additional visits", unavailable)

    def test_confirm_one_date_and_restore_then_withdraw(self):
        original = demand(self.site)
        self.assertEqual(sum("All pending on-demand" in line for line in self.summary()), 3)
        self.assertNotIn("Confirm 120 min", self.ui.render())
        _, commands = next(choices(self.planner))
        commands[1][1]()
        restored = Practice(self.path)
        self.planner = Planner(restored, restored.login("maya"))
        lines = self.summary()
        self.assertIn("3 fit · 0 pending. Dr. Choi · 120 minutes confirmed", lines[1])
        self.assertIn("45 patient minutes, 30 driving, 5 setup and transitions, 15 buffer, 25 free", lines[1])
        self.assertIn("All pending on-demand", lines[2])
        self.assertIn("All pending on-demand", lines[3])
        change(self.planner, shifts(self.planner)[self.day], 60)
        self.assertIn("60 minutes confirmed · No visits fit.", self.summary()[1])
        change(self.planner, shifts(self.planner)[self.day], 0)
        self.assertIn("All pending on-demand", self.summary()[1])
        self.assertEqual(len(self.planner.weekly_requests()), 9)
        self.assertEqual(demand(restored), original)
        self.assertFalse(self.planner.history())
        with restored.connection() as db:
            rows = db.execute("SELECT minutes,actor FROM friday_coverage ORDER BY revision").fetchall()
            self.assertEqual([row["minutes"] for row in rows], [120, 60, 0])
            self.assertTrue(all(row["actor"] for row in rows))

    def test_stale_command_cannot_replace_newer_decision_even_after_withdrawal(self):
        older = Planner(self.site, self.site.login("maya"))
        original = shifts(older)[self.day]
        change(self.planner, original, 120)
        change(self.planner, shifts(self.planner)[self.day], 0)
        with self.assertRaises(Held):
            change(older, original, 60)
        self.assertEqual(shifts(older)[self.day].minutes, 0)

    def test_date_budget_and_staff_authority_are_rechecked(self):
        for day, minutes in ((self.day, 180), (self.day - timedelta(days=1), 120), (self.day, True)):
            with self.assertRaises(Held):
                change(self.planner, Coverage(day), minutes)
        _, commands = next(choices(self.planner))
        select_role(self.planner.session, "facility", "N1")
        with self.assertRaises(PermissionError):
            commands[0][1]()
        self.assertEqual(shifts(Planner(self.site, self.site.login("maya")))[self.day].minutes, 0)

    def test_removed_demand_cannot_open_a_new_block_but_existing_shift_can_close(self):
        change(self.planner, Coverage(self.day), 60)
        form = self.form()
        for row in form.weekly:
            if row.day == self.day:
                self.ui.withdraw_request(form, row)
        current = shifts(self.planner)[self.day]
        with self.assertRaises(Held):
            change(self.planner, current, 120)
        _, commands = next(choices(self.planner))
        self.assertEqual(len(commands), 1)
        commands[0][1]()
        self.assertEqual(shifts(self.planner)[self.day].minutes, 0)

    def test_loss_of_role_during_commit_rolls_back(self):
        authorize = friday._authorize
        calls = []

        def check(planner):
            calls.append(True)
            if len(calls) == 2:
                select_role(planner.session, "facility", "N1")
            authorize(planner)

        with patch.object(friday, "_authorize", check), self.assertRaises(PermissionError):
            change(self.planner, Coverage(self.day), 60)
        with self.site.connection() as db:
            self.assertFalse(db.execute("SELECT 1 FROM friday_coverage").fetchone())
