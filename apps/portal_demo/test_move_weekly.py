from datetime import timedelta
import json
from tempfile import TemporaryDirectory
from unittest import TestCase

from open_practice.patient_portal.workflows import Held
from friday import Coverage, change, shifts
from portal import PortalUI
from portal_model import FlutterPortal
from practice import NOW, PRACTICE, Practice, select_role
from rounds import Planner, RosterForm, demand


class MoveWeeklyTests(TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = folder.name
        self.site = Practice(self.path)
        self.ui = FlutterPortal(self.site)
        self.ui.sign_in("maya")
        self.ui.facility("N1")
        refs = ["N1-2", "N1-3"]
        self.form().apply(self.ui, refs, save=True)
        self.form().apply(self.ui, refs, save=False, weekday=0)

    def form(self):
        return RosterForm(self.site, self.ui.session, "N1")

    def labels(self):
        sections = json.loads(self.ui.render())["sections"]
        return {action["label"] for section in sections for action in section["actions"]}

    def test_review_and_move_one_resident_across_weeks_preserves_every_other_request(self):
        def click(name):
            sections = json.loads(self.ui.render())["sections"]
            action, = [a for s in sections for a in s["actions"] if a["label"] == name]
            self.ui.act(action["key"], ["N1-4"])

        before = self.form().weekly
        label = "Move 3 dates for N1-2 to Fridays"
        click(label)
        for text in ("Mon Jan 04 to Fri Jan 08", "Mon Jan 18 to Fri Jan 22", "Practice review is required"):
            self.assertIn(text, self.ui.render())
        click("Keep dates")
        self.assertEqual(self.form().weekly, before)
        click(label)
        click("Confirm new dates")
        restored = Practice(self.path)
        session = restored.login("maya")
        rows = RosterForm(restored, session, "N1").weekly
        self.assertEqual(tuple(r for r in rows if r.resident == "N1-3"), before[1::2])
        moved = [r for r in rows if r.resident == "N1-2"]
        self.assertEqual([(r.day.day, r.minutes) for r in moved], [(8, 15), (15, 15), (22, 15)])
        self.assertFalse(restored.appointments(session))
        with restored.connection() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM weekly_request_moves").fetchone()[0], 3)

    def test_review_does_not_expose_or_misstate_confirmed_friday_coverage(self):
        for save in (True, False):
            self.form().apply(self.ui, ["N1-4"], save=save, weekday=None if save else 4)
        planner = Planner(self.site, self.site.login("maya"))
        days = [row.day for row in self.form().weekly if row.resident == "N1-4"]
        self.assertEqual(len(days), 3)
        for day in days:
            change(planner, Coverage(day), 120)
        self.assertTrue(all(shifts(planner)[day].minutes == 120 for day in days))
        form = self.form()
        dict(self.ui.date_actions(form))["Move 3 dates for N1-2 to Fridays"]()
        review = self.ui.render()
        self.assertNotIn("Friday coverage needs confirmation", review)
        self.assertNotIn("Dr. Choi", review)
        self.assertIn("Practice review is required. No time is reserved.", review)

    def test_resident_move_rechecks_exact_dates_and_does_not_merge_mixed_weekdays(self):
        form = self.form()
        group = form.weekly[::2]
        targets = tuple(row.day + timedelta(days=2) for row in group)
        args = self.ui.session, form.selection
        with self.assertRaises(Held):
            form.queue.move_resident(*args, group[:2], targets[:2])
        with self.assertRaises(Held):
            form.queue.move_resident(*args, group, (*targets[:2], group[2].alternate()))
        form.queue.move_weekly(*args, group[1], group[1].alternate())
        with self.assertRaises(Held):
            form.queue.move_resident(*args, group, targets)
        self.assertNotIn("Move 3 dates for N1-2 to Wednesdays", self.labels())
        self.assertIn("Move 3 dates for N1-3 to Wednesdays", self.labels())

    def test_resident_move_rolls_back_if_a_later_history_insert_is_skipped(self):
        form = self.form()
        group = form.weekly[::2]
        with self.site.connection() as db:
            db.execute("CREATE TRIGGER skip_history BEFORE INSERT ON weekly_request_moves "
                       "WHEN (SELECT count(*) FROM weekly_request_moves)=1 BEGIN SELECT RAISE(IGNORE); END")
        with self.assertRaises(Held):
            form.queue.move_resident(self.ui.session, form.selection, group, tuple(r.alternate() for r in group))
        self.assertEqual(self.form().weekly, form.weekly)
        with self.site.connection() as db:
            self.assertFalse(db.execute("SELECT 1 FROM weekly_request_moves").fetchone())

    def test_move_date_keeps_other_weeks_and_records_each_change(self):
        label = "Move 2 requests · Jan 04 to Jan 06"
        self.assertIn(label, self.labels())
        html = PortalUI(self.site)
        html.sign_in("maya")
        html.facility("N1")
        self.assertIn(label, html.render())
        before = self.form()
        dict(self.ui.date_actions(before))[label]()
        self.assertIn("No time is reserved", self.ui.message)
        restored = Practice(self.path)
        session = restored.login("maya")
        current = RosterForm(restored, session, "N1").weekly
        self.assertEqual(current[2:], before.weekly[2:])
        self.assertEqual([(row.resident, row.day.day, row.minutes) for row in current[:2]],
                         [("N1-2", 6, 15), ("N1-3", 6, 15)])
        self.assertFalse(RosterForm(restored, session, "N2").weekly)
        self.assertFalse(restored.appointments(session))
        with restored.connection() as db:
            revisions = db.execute("SELECT resident,original_revision,new_revision FROM weekly_request_moves")
            self.assertCountEqual([tuple(row) for row in revisions],
                                  [(a.resident, a.revision, b.revision) for a, b in zip(before.weekly[:2], current)])

    def test_concurrent_addition_or_withdrawal_rejects_the_entire_displayed_group(self):
        form = self.form()
        move = dict(self.ui.date_actions(form))["Move 2 requests · Jan 04 to Jan 08"]
        other = FlutterPortal(self.site)
        other.sign_in("maya")
        other.facility("N1")
        for save in (True, False):
            current = RosterForm(self.site, other.session, "N1")
            current.apply(other, ["N1-4"], save=save, weekday=None if save else 0)
        with self.assertRaises(Held):
            move()
        current = self.form()
        self.assertEqual(len(current.weekly), 9)
        move = dict(self.ui.date_actions(current))["Move 3 requests · Jan 04 to Jan 08"]
        other_form = RosterForm(self.site, other.session, "N1")
        other.withdraw_request(other_form, other_form.weekly[2])
        with self.assertRaises(Held):
            move()
        self.assertEqual(self.form().weekly[:2], form.weekly[:2])

    def test_failure_on_second_request_rolls_back_first_request_and_history(self):
        form = self.form()
        with self.site.connection() as db:
            db.execute("CREATE TRIGGER hold_last BEFORE UPDATE ON weekly_requests "
                       "WHEN OLD.resident='N1-3' BEGIN SELECT RAISE(IGNORE); END")
        with self.assertRaises(Held):
            dict(self.ui.date_actions(form))["Move 2 requests · Jan 04 to Jan 06"]()
        self.assertEqual(form.weekly, self.form().weekly)
        with self.site.connection() as db:
            self.assertFalse(db.execute("SELECT 1 FROM weekly_request_moves").fetchone())

    def test_date_group_needs_a_common_destination_and_current_site(self):
        form = self.form()
        move = dict(self.ui.date_actions(form))["Move 2 requests · Jan 04 to Jan 08"]
        select_role(self.ui.session, "facility", "N2")
        with self.assertRaises(PermissionError):
            move()
        period = self.site.roster.active_periods(PRACTICE, "group-N1", "N1", ("N1-3",))["N1-3"]
        self.site.roster.discharge("left", period, at=NOW + timedelta(days=3))
        labels = self.labels()
        self.assertNotIn("Move 2 requests · Jan 04 to Jan 08", labels)
        self.assertIn("Move 2 requests · Jan 04 to Jan 06", labels)

    def test_date_withdrawal_needs_review_and_preserves_other_dates_on_restart(self):
        before = self.form().weekly
        label = "Review withdrawal · 2 requests · Jan 04"

        def click(name):
            sections = json.loads(self.ui.render())["sections"]
            action, = [a for s in sections for a in s["actions"] if a["label"] == name]
            self.ui.act(action["key"], ["N1-4"])

        click(label)
        self.assertIn("N1-2 (15 min), N1-3 (15 min)", self.ui.render())
        click("Keep requests")
        self.assertEqual(before, self.form().weekly)
        click(label)
        click("Confirm withdrawal")
        restored = Practice(self.path)
        self.assertEqual(RosterForm(restored, restored.login("maya"), "N1").weekly, before[2:])
        with restored.connection() as db:
            history = db.execute("SELECT resident,revision FROM withdrawn_weekly_requests")
            self.assertCountEqual([tuple(item) for item in history], [(r.resident, r.revision) for r in before[:2]])

    def test_new_request_invalidates_withdrawal_and_failed_delete_rolls_back(self):
        form = self.form()
        other = FlutterPortal(self.site)
        other.sign_in("maya")
        other.facility("N1")
        for save in (True, False):
            f = RosterForm(self.site, other.session, "N1")
            f.apply(other, ["N1-4"], save=save, weekday=None if save else 0)
        with self.assertRaises(Held):
            form.queue.withdraw_date(form.session, form.selection, form.weekly[:2])
        self.ui.withdraw_review(form, form.weekly[:2])
        self.assertIn("Requests changed", self.ui.message)
        current = self.form()
        with self.site.connection() as db:
            db.execute("CREATE TRIGGER keep_one BEFORE DELETE ON weekly_requests "
                       "WHEN OLD.resident='N1-3' BEGIN SELECT RAISE(IGNORE); END")
        with self.assertRaises(Held):
            current.queue.withdraw_date(current.session, current.selection, current.weekly[:3])
        self.assertEqual(current.weekly, self.form().weekly)
        with self.site.connection() as db:
            self.assertFalse(db.execute("SELECT 1 FROM withdrawn_weekly_requests").fetchone())

    def test_one_move_survives_restart_and_preserves_siblings(self):
        prior = demand(self.site)
        form = self.form()
        row = form.weekly[0]
        self.ui.move_request(form, row)
        self.assertIn("Awaiting practice review. No time is reserved.", self.ui.message)
        self.assertNotIn("coverage", self.ui.message)
        restored = Practice(self.path)
        items = RosterForm(restored, restored.login("maya"), "N1").weekly
        self.assertEqual(set(form.weekly[1:]), {v for v in items if v.day != row.alternate()})
        moved, = [v for v in items if v.day == row.alternate()]
        self.assertEqual((moved.resident, moved.minutes), (row.resident, row.minutes))
        self.assertNotIn(moved.revision, self.ui.render())
        self.assertEqual(demand(restored), prior)
        requests = Planner(restored, restored.login("maya")).weekly_requests()
        self.assertEqual(len(requests), 6)
        self.assertEqual(sum("On-demand" in r for r in requests), 1)
        with restored.connection() as db:
            history = db.execute("SELECT * FROM weekly_request_moves").fetchone()
            self.assertEqual((history["original_revision"], history["new_revision"]), (row.revision, moved.revision))
            self.assertTrue(history["moved_by"] and history["grant_id"])

    def test_round_trip_invalidates_both_old_actions(self):
        stale = RosterForm(self.site, self.site.login("maya"), "N1")
        row = stale.weekly[0]
        self.ui.move_request(self.form(), row)
        current = self.form()
        moved = next(v for v in current.weekly if v.day == row.alternate())
        self.ui.move_request(current, moved)
        for command in (self.ui.move_request, self.ui.withdraw_request):
            with self.assertRaises(Held):
                command(stale, row)
        self.assertEqual(len(self.form().weekly), 6)
        self.assertNotEqual(self.form().weekly[0].revision, row.revision)

    def test_destination_must_still_be_in_service(self):
        form = self.form()
        row = form.weekly[0]
        period = self.site.roster.active_periods(PRACTICE, "group-N1", "N1", (row.resident,))[row.resident]
        self.site.roster.discharge("depart", period, at=NOW + timedelta(days=3))
        with self.assertRaises(Held):
            self.ui.move_request(form, row)
        self.assertIn(row, self.form().weekly)
        page = self.labels()
        self.assertNotIn(row.move_label(), page)
        self.assertIn(row.withdrawal_label(), page)

    def test_destination_conflict_preserves_both_pending_records(self):
        form = self.form()
        row = form.weekly[0]
        with self.site.connection() as db:
            db.execute("INSERT INTO weekly_requests SELECT practice,organization,site,resident,admission,?,"
                       "minutes,revision,actor,grant_id,created FROM weekly_requests WHERE resident=? AND day=?",
                       (row.alternate().isoformat(), row.resident, row.day.isoformat()))
        with self.assertRaises(Held):
            self.ui.move_request(form, row)
        self.assertEqual(len(self.form().weekly), 7)
        self.assertNotIn(row.move_label(), self.labels())
        with self.site.connection() as db:
            self.assertFalse(db.execute("SELECT 1 FROM weekly_request_moves").fetchone())

    def test_rollback_if_membership_changes_before_commit(self):
        form = self.form()
        original = form.queue._check
        calls = []

        def recheck(*args):
            calls.append(True)
            if len(calls) == 2:
                select_role(self.ui.session, "facility", "N2")
            original(*args)

        form.queue._check = recheck
        try:
            with self.assertRaises(PermissionError):
                self.ui.move_request(form, form.weekly[0])
        finally:
            form.queue._check = original
        self.assertEqual(form.weekly, self.form().weekly)
        with self.site.connection() as db:
            self.assertFalse(db.execute("SELECT 1 FROM weekly_request_moves").fetchone())
