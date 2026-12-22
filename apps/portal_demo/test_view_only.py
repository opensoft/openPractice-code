import json
from secrets import token_hex
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from open_practice.patient_portal.workflows import Held
from portal import PortalUI, VIEW_ONLY
from portal_model import FlutterPortal
from practice import ACCESS, Practice, schedulable


class FamilyScopeTests(TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = folder.name
        self.site = Practice(self.path)
        self.ui = FlutterPortal(self.site)
        self.ui.sign_in("maya")
        self.ui.register(["nia", "eli"])
        self.site.simulate_review("maya", "match", ["nia", "eli"])
        self.ui.navigate(self.ui.intake)

    def approve(self, label, people):
        page = json.loads(self.ui.render())
        key = next(a["key"] for s in page["sections"] for a in s["actions"] if a["label"] == label)
        self.ui.act(key, people)

    def test_mixed_rights_survive_restart_and_restrict_search(self):
        self.approve(VIEW_ONLY, ["nia"])
        self.approve("Simulate practice approval", ["eli"])
        restored = Practice(self.path)
        ui = FlutterPortal(restored)
        ui.sign_in("maya")
        body = str(json.loads(ui.render()))
        self.assertIn("2 connected patients", body)
        self.assertIn("Nia · Dependent · View only until", body)
        self.assertNotIn(self.site.intake("maya")["nia"]["id"], body)
        self.assertEqual(list(schedulable(ui.session)), ["eli"])
        ui.family()
        choices = json.loads(ui.render())["sections"][0]["choices"]
        self.assertEqual([c["ref"] for c in choices], ["eli"])
        with self.assertRaises(Held):
            ui.find(["nia", "eli"])
        self.assertFalse(ui.offers)
        ui.find(["eli"])
        self.assertTrue(ui.offers)

    def test_view_only_access_cannot_be_upgraded_by_a_stale_approval(self):
        stale = self.ui.review_action("approve", self.site.intake("maya"))
        self.approve(VIEW_ONLY, ["nia", "eli"])
        with self.assertRaises(Held):
            stale(["nia"])
        html = PortalUI(self.site)
        html.sign_in("maya")
        page = html.render()
        self.assertEqual(page.count("View only until"), 2)
        self.assertNotIn("Schedule family", page)
        self.assertNotIn("Withdraw registration", page)
        self.assertFalse(schedulable(html.session))
        self.assertFalse(self.site.pending("maya"))

    def test_completed_view_only_household_has_a_useful_final_screen(self):
        self.ui.register(["maya", "theo"])
        self.site.simulate_review("maya", "match", ["maya", "theo"])
        self.approve(VIEW_ONLY, ["maya", "nia", "eli", "theo"])
        for client in (PortalUI, FlutterPortal):
            ui = client(self.site)
            ui.sign_in("maya")
            page = ui.render()
            self.assertEqual(page.count("View only until"), 4)
            self.assertNotIn("Add Login", page)
            self.assertNotIn("Schedule family", page)
            ui.navigate(ui.intake)
            result = ui.render()
            self.assertIn("Registration complete", result)
            self.assertNotIn("Schedule family", result)

    # Keep scanning the complete response without random keys spelling a name like "Nia".
    @patch("portal_model.token_urlsafe", token_hex)
    def test_revocation_and_household_isolation(self):
        self.approve(VIEW_ONLY, ["nia"])
        self.ui.navigate(self.ui.accounts)
        self.assertIn("Nia · Dependent", str(json.loads(self.ui.render())))
        self.site.verify()
        other = FlutterPortal(self.site)
        other.sign_in("lea")
        self.assertNotIn("Nia", other.render())
        grant = self.site.intake("maya")["nia"]["id"]
        with self.site.command() as api:
            ACCESS.revoke(api, "reviewer", grant)
        self.assertNotIn("Nia", self.ui.render())
        self.assertIn("Plan rounds", self.ui.render())
