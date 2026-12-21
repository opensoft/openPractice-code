import json
from tempfile import TemporaryDirectory
from unittest import TestCase

from open_practice.patient_portal.workflows import Held
from portal_model import FlutterPortal
from practice import Practice, select_role
from rounds import Planner, RosterForm, demand


class WeeklyWithdrawalTests(TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = folder.name
        self.site = Practice(self.path)
        self.ui = FlutterPortal(self.site)
        self.ui.sign_in("maya")
        self.ui.facility("N1")
        self.submit(["N1-2", "N1-3"])

    def form(self):
        return RosterForm(self.site, self.ui.session, "N1")

    def submit(self, refs):
        self.form().apply(self.ui, refs, save=True)
        self.form().apply(self.ui, refs, save=False, weekday=4)

    def test_one_date_only_and_history_survive_restart(self):
        before = demand(self.site)
        page = json.loads(self.ui.render())
        key = next(a["key"] for s in page["sections"] for a in s["actions"] if a["label"] == "Withdraw N1-2 · Jan 15")
        self.ui.act(key, ["N1-3"])
        restored = Practice(self.path)
        current = RosterForm(restored, restored.login("maya"), "N1")
        expected = {(r, day) for r in ("N1-2", "N1-3") for day in (8, 15, 22)} - {("N1-2", 15)}
        self.assertEqual({(row.resident, row.day.day) for row in current.weekly}, expected)
        self.assertEqual(len(Planner(restored, restored.login("maya")).weekly_requests()), 5)
        self.assertEqual(demand(restored), before)
        with restored.connection() as db:
            row, = db.execute("SELECT * FROM withdrawn_weekly_requests")
            self.assertEqual((row["resident"], row["day"]), ("N1-2", "2027-01-15"))
            self.assertTrue(row["withdrawn_by"] and row["original_grant"])
            self.assertNotIn(row["revision"], str(page))

    def test_delayed_action_cannot_remove_a_reissued_date(self):
        session = self.site.login("maya")
        older = RosterForm(self.site, session, "N1")
        original = older.weekly[0]
        form = self.form()
        for row in form.weekly:
            if row.resident == original.resident:
                self.ui.withdraw_request(form, row)
        self.assertIn(original.resident, self.form().available)
        self.submit([original.resident])
        with self.assertRaises(Held):
            older.queue.withdraw_weekly(session, older.selection, original)
        self.assertEqual(len(self.form().weekly), 6)

    def test_switch_and_logout_and_store_isolation(self):
        form = self.form()
        row = form.weekly[0]
        select_role(self.ui.session, "facility", "N2")
        with self.assertRaises(PermissionError):
            self.ui.withdraw_request(form, row)
        with TemporaryDirectory() as folder:
            other = Practice(folder).login("maya")
            with self.assertRaises(PermissionError):
                form.queue.withdraw_weekly(other, select_role(other, "facility", "N1"), row)
        current = self.form()
        self.assertEqual(len(current.weekly), 6)
        self.ui.sign_out()
        with self.assertRaises(PermissionError):
            self.ui.withdraw_request(current, row)

    def test_rollback_if_membership_changes_during_the_write(self):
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
                self.ui.withdraw_request(form, form.weekly[0])
        finally:
            form.queue._check = original
        self.assertEqual(len(self.form().weekly), 6)
        with self.site.connection() as db:
            self.assertFalse(db.execute("SELECT 1 FROM withdrawn_weekly_requests").fetchone())
