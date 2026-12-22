from datetime import timedelta
import json
from tempfile import TemporaryDirectory
from unittest import TestCase

from open_practice.patient_portal.workflows import Held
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
