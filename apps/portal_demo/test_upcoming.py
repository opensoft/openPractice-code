import json
from tempfile import TemporaryDirectory
from unittest import TestCase

from open_practice.patient_portal.workflows import Held
from portal import PortalUI
from portal_model import FlutterPortal
from practice import DAYS, FamilyFilter, Practice, connected, schedulable, select_role


class UpcomingTests(TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = folder.name
        self.site = Practice(self.path)
        self.ui = FlutterPortal(self.site)
        self.ui.sign_in("maya")
        self.ui.register(["maya", "eli", "nia"])
        self.site.simulate_review("maya", "match", ["maya", "eli", "nia"])
        self.site.simulate_review("maya", "approve", ["maya", "eli"])
        self.site.simulate_review("maya", "view", ["nia"])
        self.grants = connected(self.ui.session.my_accounts())

    def book(self, refs, day, provider):
        self.ui.family()
        self.ui.find(refs, filters=FamilyFilter(day, provider))
        self.ui.confirm(self.ui.offers[0], "book-" + day.isoformat())

    def test_group_and_separate_bookings_have_one_next_visit_after_restart(self):
        self.book(["maya", "eli"], DAYS[2], "Dr. Lake")
        self.book(["eli"], DAYS[0], "Dr. Aspen")
        restored = Practice(self.path)
        ui = FlutterPortal(restored)
        ui.sign_in("maya")
        actions = json.loads(ui.render())["sections"][0]["actions"]
        key = next(a["key"] for a in actions if a["label"] == "Visits for Eli")
        ui.act(key, ["maya"])
        page = json.loads(ui.render())
        self.assertEqual(page["heading"], "Visits for Eli")
        first, later = page["sections"]
        self.assertEqual(first["heading"], "Next visit")
        self.assertIn("Dr. Aspen", first["lines"][0])
        self.assertIn("Dr. Lake", later["lines"][0])
        self.assertNotIn("Maya", str(page))
        other = PortalUI(restored)
        other.sign_in("maya")
        other.open_visits(schedulable(other.session)["maya"])
        html = other.render()
        self.assertIn("Dr. Lake", html)
        self.assertNotIn("Dr. Aspen", html)

    def test_empty_calendar_is_distinct_from_denied_or_switched_access(self):
        self.assertNotIn("Visits for Nia", self.ui.render())
        self.ui.open_visits(self.grants["eli"])
        self.assertIn("No upcoming confirmed appointments", self.ui.render())
        select_role(self.ui.session, "facility", "N1")
        with self.assertRaises(PermissionError):
            self.ui.render()
        self.ui.open_visits(self.grants["nia"])
        with self.assertRaises(PermissionError):
            self.ui.render()

    def test_revocation_between_read_and_delivery_and_stale_button(self):
        grant = self.grants["eli"]
        self.ui.open_visits(grant)
        check = self.ui.session.require
        reviewer = self.site.login("maya")

        def changed(selection, operation):
            result = check(selection, operation)
            self.site.simulate_revocation("maya", reviewer, grant)
            return result

        self.ui.session.require = changed
        with self.assertRaises(PermissionError):
            self.ui.render()
        with self.assertRaises(PermissionError):
            self.ui.open_visits(grant)

    def test_cross_scope_and_wrong_store_denied(self):
        session = self.ui.session
        token = session.switch(self.grants["eli"].id)
        with self.assertRaises(Held):
            self.site.upcoming(session, token, self.grants["maya"])
        with TemporaryDirectory() as other, self.assertRaises(Held):
            Practice(other).upcoming(session, token, self.grants["eli"])
        session.logout()
        with self.assertRaises(PermissionError):
            self.site.upcoming(session, token, self.grants["eli"])
