import json
from tempfile import TemporaryDirectory
from unittest import TestCase

from open_practice.patient_portal.workflows import Held
from portal import PortalUI
from portal_model import FlutterPortal
from practice import Practice, connected


class AccessReviewTests(TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = folder.name
        self.site = Practice(self.path)
        self.ui = FlutterPortal(self.site)
        self.ui.sign_in("maya")
        self.ui.register(["nia", "eli", "theo"])
        self.site.simulate_review("maya", "match", ["nia", "eli", "theo"])
        self.site.simulate_review("maya", "approve", ["nia", "eli"])
        self.site.simulate_review("maya", "view", ["theo"])
        self.grants = connected(self.ui.session.my_accounts())

    def test_revocation_does_not_cancel_or_reassign_confirmed_visits(self):
        self.ui.family()
        self.ui.find(["nia", "eli"])
        self.ui.confirm(self.ui.offers[0], "pair")
        self.ui.navigate(self.ui.access_review)
        body = self.ui.render()
        self.assertNotIn(self.grants["nia"].id, body)
        key = next(a["key"] for s in json.loads(body)["sections"] for a in s["actions"]
                   if a["label"] == "Simulate revocation for Nia")
        self.ui.act(key, ["eli"])
        restored = Practice(self.path)
        session = restored.login("maya")
        self.assertEqual(set(connected(session.my_accounts())), {"eli", "theo"})
        self.assertEqual([r["patient"] for r in restored.appointments(session)], ["eli"])
        with restored.connection() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM visits WHERE state='confirmed'").fetchone()[0], 2)
            log = db.execute("SELECT actor,patient FROM audit WHERE action='representation' AND outcome='revoked'")
            self.assertEqual([tuple(r) for r in log], [("reviewer", "nia")])
        self.assertIn("Plan rounds", self.ui.render())
        self.assertIn("Willow Court", self.ui.render())

    def test_another_browser_cannot_display_or_confirm_stale_offers(self):
        browsers = [PortalUI(self.site), FlutterPortal(self.site)]
        for browser in browsers:
            browser.sign_in("maya")
            browser.family()
            browser.find(["nia", "eli"])
            self.assertTrue(browser.offers)
        old = browsers[0].offers[0]
        self.ui.end_access(self.grants["eli"])
        for browser in browsers:
            page = browser.render()
            self.assertNotIn("Eli", page)
            self.assertNotIn("Confirm appointments", page)
            self.assertIn("Family access changed", page)
        with self.assertRaises((PermissionError, Held)):
            browsers[0].confirm(old, "stale")
        self.assertFalse(self.site.appointments(self.ui.session))

    def test_calendar_returns_to_accounts_when_only_view_access_remains(self):
        browsers = [PortalUI(self.site), FlutterPortal(self.site)]
        for browser in browsers:
            browser.sign_in("maya")
            browser.family()
        browsers[0].find(["nia", "eli"])
        self.ui.end_access(self.grants["eli"])
        self.ui.end_access(self.grants["nia"])
        for browser in browsers:
            page = browser.render()
            self.assertEqual(browser.screen, browser.accounts)
            self.assertIn("No patients are available for scheduling", page)
            self.assertIn("Theo", page)
            self.assertNotIn("Confirm appointments", page)
            for label, _ in browser.searches():
                self.assertNotIn(label, page)
            self.assertFalse(browser.offers)

    def test_bind_reviewer_simulation_to_active_relationship_and_practice(self):
        self.site.verify()
        grant = self.grants["theo"]
        with self.assertRaises(Held):
            self.site.simulate_revocation("lea", self.site.login("lea"), grant)
        with TemporaryDirectory() as other, self.assertRaises(Held):
            self.site.simulate_revocation("maya", Practice(other).login("maya"), grant)
        self.ui.end_access(grant)
        self.assertNotIn("Theo", self.ui.render())
        with self.assertRaises(Held):
            self.ui.end_access(grant)
        session = self.ui.session
        self.ui.sign_out()
        with self.assertRaises(PermissionError):
            self.site.simulate_revocation("maya", session, self.grants["nia"])
