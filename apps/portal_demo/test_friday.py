from datetime import timedelta
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

import friday

from dated_capacity import capacity_lines
from friday import Coverage, DATES, change, choices, shifts
from open_practice.patient_portal.workflows import Held
from portal_model import FlutterPortal
from practice import NOW, PRACTICE, Practice, select_role
from rounds import Planner, RosterForm, demand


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

    def test_departure_after_friday_shift_does_not_displace_a_visit(self):
        self.ui.facility("N2")
        refs = ["N2-2", "N2-3", "N2-4"]
        for save in (True, False):
            form = RosterForm(self.site, self.ui.session, "N2")
            form.apply(self.ui, refs, save=save, weekday=None if save else 4)
        change(self.planner, Coverage(self.day), 120)
        before = self.summary()[1]
        self.assertIn("Dated visits that fit · N1-2, N1-3, N1-4, N2-2.", before)
        periods = self.site.roster.active_periods(PRACTICE, "group-N2", "N2", refs)
        self.site.roster.discharge("after", periods["N2-2"], at=NOW + timedelta(days=4, hours=3, minutes=30))
        self.assertEqual(self.summary()[1], before)
        early = self.site.roster.active_periods(PRACTICE, "group-N1", "N1", ("N1-2",))["N1-2"]
        self.site.roster.discharge("early", early, at=NOW + timedelta(days=4, hours=1, minutes=34))
        self.assertIn("N1-2", self.summary()[1].split("Still pending · ")[1])

    def test_confirm_one_date_and_restore_then_withdraw(self):
        original = demand(self.site)
        self.assertEqual(sum("All pending on-demand" in line for line in self.summary()), 3)
        self.assertNotIn("Confirm 120 min", self.ui.render())
        _, commands = next(choices(self.planner))
        commands[1][1]()
        restored = Practice(self.path)
        self.planner = Planner(restored, restored.login("maya"))
        lines = self.summary()
        self.assertIn("120 minutes confirmed · 3 fit · 0 pending", lines[1])
        self.assertIn("45 patient minutes, 30 driving, 5 setup and transitions, 15 buffer, 25 free", lines[1])
        self.assertIn("All pending on-demand", lines[2])
        self.assertIn("All pending on-demand", lines[3])
        change(self.planner, shifts(self.planner)[self.day], 60)
        self.assertIn("60 minutes confirmed · All pending", self.summary()[1])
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
