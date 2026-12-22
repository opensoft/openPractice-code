import json
from datetime import timedelta
from tempfile import TemporaryDirectory
from unittest import TestCase

from dated_capacity import capacity_lines, overflow_route, route_for_day
from open_practice.patient_portal.workflows import Held
from open_practice.rounds_simulator import Visit
from portal_model import FlutterPortal
from practice import NOW, PRACTICE, Practice, ROSTERS
from rounds import Planner, RosterForm, WEEK, demand


class WednesdayTests(TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = folder.name
        self.site = Practice(self.path)
        self.ui = FlutterPortal(self.site)
        self.ui.sign_in("maya")
        self.ui.facility("N2")
        self.refs = ["N2-2", "N2-3", "N2-4"]
        self.form().apply(self.ui, self.refs, save=True)

    def form(self):
        return RosterForm(self.site, self.ui.session, "N2")

    def test_preview_and_submit_three_wednesdays_and_protect_existing_work(self):
        initial = demand(self.site)
        page = json.loads(self.ui.render())
        self.assertIn("Wed Jan 06, Wed Jan 13, Wed Jan 20", str(page))
        button = next(a for a in page["sections"][0]["actions"] if a["label"] == "Request 3 Wednesdays")
        self.ui.act(button["key"], self.refs)
        restored = Practice(self.path)
        planner = Planner(restored, restored.login("maya"))
        lines = capacity_lines(planner, planner.snapshot())
        self.assertEqual(len(lines), 4)
        self.assertIn("Wed Jan 06 · 3 requested · 120-minute block · 0 fit", lines[1])
        self.assertIn("Dr. Vale could cover 3 more", lines[1])
        self.assertIn("Wed Jan 13 · 3 requested · 120-minute block · 3 fit", lines[2])
        self.assertIn("Wed Jan 20", lines[3])
        self.assertEqual(len(planner.weekly_requests()), 9)
        self.assertEqual(demand(restored), initial)

    def test_wednesday_charges_travel_and_protects_its_own_work_in_each_budget(self):
        p = Planner(self.site, self.site.login("maya"))
        data = p.snapshot()
        visits = [Visit(r, s, 15) for s, rows in ROSTERS.items() for r in rows[1:]]
        day = WEEK + timedelta(days=2)
        primary = route_for_day(data, day, visits)
        other = overflow_route(data, day, visits, primary, {})
        self.assertTrue({"N2-1", "S2-1"} <= set(primary.scheduled))
        self.assertFalse(set(primary.scheduled) & set(other.scheduled))
        for plan in (primary, other):
            used = plan.patient_minutes + plan.drive_minutes + plan.overhead_minutes + plan.buffer_minutes
            self.assertEqual(used + plan.remaining_minutes, 120)
        self.assertNotIn("S2", other.order)

    def test_after_shift_discharge_does_not_change_wednesday_priority(self):
        self.form().apply(self.ui, self.refs, save=False, weekday=2)
        self.ui.facility("N1")
        for save in (True, False):
            RosterForm(self.site, self.ui.session, "N1").apply(
                self.ui, list(ROSTERS["N1"][1:]), save=save, weekday=None if save else 2)
        planner = Planner(self.site, self.site.login("maya"))
        before = capacity_lines(planner, planner.snapshot())[2]
        self.assertIn("Dated visits that fit · N1-2, N1-3, N1-4, N2-2.", before)
        periods = self.site.roster.active_periods(PRACTICE, "group-N2", "N2", self.refs)
        self.site.roster.discharge("after", periods["N2-2"], at=NOW + timedelta(days=9, hours=3, minutes=30))
        self.assertEqual(capacity_lines(planner, planner.snapshot())[2], before)
        self.site.roster.discharge("early", periods["N2-3"], at=NOW + timedelta(days=9, hours=1, minutes=34))
        self.assertIn("Check service dates · N2-3", capacity_lines(planner, planner.snapshot())[2])

    def test_move_only_within_week_and_recheck_discharges(self):
        self.form().apply(self.ui, self.refs, save=False, weekday=0)
        row = self.form().weekly[0]
        wed = row.day + timedelta(days=2)
        self.assertIn(wed, row.destinations)
        for days in (0, 1, 9):
            with self.assertRaises(Held):
                self.ui.move_request(self.form(), row, row.day + timedelta(days=days))
        period = self.site.roster.active_periods(PRACTICE, "group-N2", "N2", (row.resident,))[row.resident]
        self.site.roster.discharge("leave", period, at=NOW + timedelta(days=2))
        with self.assertRaises(Held):
            self.ui.move_request(self.form(), row, wed)
        self.assertNotIn(wed, self.form().weekly[0].destinations)
        self.assertIn(row, self.form().weekly)
