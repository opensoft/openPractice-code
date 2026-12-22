from tempfile import TemporaryDirectory
from unittest import TestCase

from open_practice.patient_portal.workflows import Held
from portal import PortalUI
from portal_model import FlutterPortal
from practice import Practice, schedulable


class RenewalTests(TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = folder.name
        self.site = Practice(self.path)
        self.ui = FlutterPortal(self.site)
        self.ui.sign_in("maya")
        self.ui.register(["maya", "eli", "nia", "theo"])
        for stage in ("match", "approve"):
            self.site.simulate_review("maya", stage, ["maya", "eli", "nia", "theo"])
        self.grant = schedulable(self.ui.session)["nia"]

    def request(self):
        self.site.request_review("maya", self.ui.session, "nia", self.grant.id, 0)

    def test_review_issues_new_grant_and_does_not_reactivate_old_offer(self):
        stale = PortalUI(self.site)
        stale.sign_in("maya")
        stale.family()
        stale.find(["eli", "nia"])
        old = stale.offers[0]
        self.ui.end_access(self.grant)
        self.assertIn("Add Login", self.ui.render())
        self.request()
        self.assertEqual(set(self.site.pending("maya")), {"nia"})
        with self.assertRaises(Held):
            self.request()
        self.site.simulate_review("maya", "match", ["nia"])
        self.assertNotIn("nia", schedulable(self.ui.session))
        self.site.simulate_review("maya", "approve", ["nia"])
        self.assertNotEqual(self.grant.id, schedulable(self.ui.session)["nia"].id)
        with self.assertRaises((PermissionError, Held)):
            stale.confirm(old, "stale")
        self.assertNotIn("Confirm appointments", stale.render())
        self.assertFalse(self.site.renewable("maya"))
        with self.site.connection() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM people WHERE id='nia'").fetchone()[0], 1)
            rows = db.execute("SELECT revoked,proof FROM family_access WHERE patient='nia' ORDER BY rowid").fetchall()
            self.assertEqual(len(rows), 2)
            self.assertNotEqual(rows[0]["proof"], rows[1]["proof"])
            self.assertIsNotNone(rows[0]["revoked"])
            self.assertIsNone(rows[1]["revoked"])

    def test_withdrawn_request_and_restricted_decision_survive_restart(self):
        self.ui.end_access(self.grant)
        self.request()
        self.ui.withdraw(self.site.pending("maya")["nia"])
        with self.assertRaises(Held):
            self.request()
        self.ui.navigate(self.ui.intake)
        label, command = next(self.ui.renewal_actions())
        self.assertEqual(label, "Request new review for Nia")
        command()
        restored = Practice(self.path)
        for stage in ("match", "view"):
            restored.simulate_review("maya", stage, ["nia"])
        browser = PortalUI(restored)
        browser.sign_in("maya")
        self.assertIn("Nia · Dependent · View only", browser.render())
        self.assertNotIn("nia", schedulable(browser.session))

    def test_registry_retirement_after_revocation_disables_stale_request(self):
        self.ui.end_access(self.grant)
        _, command = next(self.ui.renewal_actions())
        with self.site.connection() as db:
            db.execute("UPDATE people SET active=0 WHERE id='nia'")
        self.ui.navigate(self.ui.intake)
        self.assertNotIn("Request new review for Nia", self.ui.render())
        with self.assertRaises(Held):
            command()
        self.assertFalse(self.site.pending("maya"))
        self.assertFalse(self.site.renewable("maya"))

    def test_reused_registry_id_after_submission_cannot_inherit_renewal(self):
        self.ui.end_access(self.grant)
        self.request()
        restored = Practice(self.path)
        with restored.connection() as db:
            old = db.execute("SELECT * FROM people WHERE id='nia'").fetchone()
            db.execute("DELETE FROM people WHERE id='nia'")
            db.execute("INSERT INTO people VALUES(?,?,?,?,1,NULL,NULL,1,1)",
                       ("nia", old["practice"], old["office"], "Different fixture"))
        with self.assertRaises(Held):
            restored.simulate_review("maya", "match", ["nia"])
        with self.assertRaises(Held):
            restored.simulate_review("maya", "approve", ["nia"])
        self.assertIsNone(restored.intake("maya")["nia"]["patient"])
        self.assertNotIn("nia", schedulable(restored.login("maya")))
        with restored.connection() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM people WHERE id='nia'").fetchone()[0], 1)
            self.assertEqual(db.execute("SELECT count(*) FROM family_access WHERE patient='nia'").fetchone()[0], 1)

    def test_scope_and_stale_review_controls(self):
        with self.assertRaises(Held):
            self.request()
        self.ui.end_access(self.grant)
        self.site.verify()
        for who, session in [("lea", self.site.login("lea")), ("maya", self.site.login("lea"))]:
            with self.assertRaises(Held):
                self.site.request_review(who, session, "nia", self.grant.id, 0)
        with TemporaryDirectory() as path, self.assertRaises(Held):
            self.site.request_review("maya", Practice(path).login("maya"), "nia", self.grant.id, 0)
        _, command = next(self.ui.renewal_actions())
        self.ui.session.logout()
        with self.assertRaises(PermissionError):
            command()
        self.assertFalse(self.site.pending("maya"))
