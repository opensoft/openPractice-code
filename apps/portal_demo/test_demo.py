"""Regression cases for the opt-in synthetic portal host."""

from tempfile import TemporaryDirectory
from unittest import TestCase

from open_practice.patient_portal.workflows import Held, SlotTaken
from practice import Practice, schedulable
from rounds import Planner, demand, request, roster_view, signature


class DemoTests(TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = folder.name
        self.site = Practice(self.path)
        self.session = self.site.login("maya")

    def enroll(self, who, session, refs):
        self.site.register(who, session, refs)
        self.site.simulate_review(who, "match", refs)
        self.assertFalse(schedulable(session))
        self.site.simulate_review(who, "approve", refs)

    def test_independent_approvals_reopen_and_scope(self):
        self.site.register("maya", self.session, ["maya", "nia", "eli"])
        self.site.simulate_review("maya", "match", ["maya", "nia"])
        with self.assertRaises(Held):
            self.site.simulate_review("maya", "approve", ["eli"])
        self.site.simulate_review("maya", "approve", ["nia"])
        self.session.logout()
        site = Practice(self.path)
        session = site.login("maya")
        self.assertEqual(list(schedulable(session)), ["nia"])
        with self.assertRaises(Held):
            site.search("maya", session, ["nia", "maya"])
        self.assertEqual(site.available("maya"), ["theo"])
        with self.assertRaises(Held):
            site.login("lea")
        site.verify()
        lea = site.login("lea")
        self.assertFalse(lea.my_accounts())
        with self.assertRaises(PermissionError):
            Planner(site, lea)
        with self.assertRaises(PermissionError):
            roster_view(site, lea, "N1")

    def test_conflict_does_not_split_family(self):
        self.site.verify()
        other = self.site.login("lea")
        refs = ["maya", "nia", "eli", "theo"]
        self.enroll("maya", self.session, refs)
        self.enroll("lea", other, ["jo"])
        first, offers = self.site.search("maya", self.session, refs)
        second, rival = self.site.search("lea", other, ["jo"])
        book = self.site.booking.confirm
        book(self.site.command, self.site.principal("lea"), other, second, "child", rival[0].choices)
        principal = self.site.principal("maya")
        with self.assertRaises(SlotTaken):
            book(self.site.command, principal, self.session, first, "all", offers[0].choices)
        self.assertFalse(self.site.appointments(self.session))
        restored = Practice(self.path)
        self.assertEqual(len(restored.appointments(restored.login("lea"))), 1)

    def test_old_closeouts_do_not_imply_a_reviewed_return(self):
        from unittest.mock import Mock
        from weekly import planner_page

        planner = Planner(self.site, self.session)
        planner.closeout("N1", 0)
        restored = Practice(self.path)
        planner = Planner(restored, restored.login("maya"))
        for i in (1, 2):
            planner.closeout("N1", i, include_return=True)
        self.assertEqual(planner.recorded("N1", returns=True), 2)
        self.assertEqual(planner.snapshot().travel["N1", "office"], 15)
        self.assertEqual(planner.snapshot().travel["office", "N1"], 12)
        ui = Mock()
        ui.button.return_value = ""
        self.assertIn("Return drive still uses the default", planner_page(ui, planner))

    def test_roster_scope_and_closeout_refresh(self):
        with self.assertRaises(Held):
            request(self.site, self.session, "N1", ["N1-2", "S1-2"])
        self.assertNotIn("N1-2", demand(self.site))
        review = Planner(self.site, self.site.login("maya"))
        first = signature(review.snapshot())
        review.compare(first)
        request(self.site, self.session, "N1", ["N1-2"])
        with self.assertRaises(Held):
            review.compare(first, "approve")
        second = signature(review.snapshot())
        review.compare(second)
        for i in range(3):
            review.closeout("N1", i, include_return=True)
            self.assertEqual(review.snapshot().visits[0].minutes, 22 if i == 2 else 15)
        with self.assertRaises(Held):
            review.compare(second, "approve")
        current = signature(review.snapshot())
        review.compare(current)
        review.compare(current, "approve")
        restored = Practice(self.path)
        person = restored.login("maya")
        planner = Planner(restored, person)
        self.assertEqual(planner.snapshot().travel["N1", "office"], 18)
        self.assertEqual(planner.snapshot().travel["office", "N1"], 12)
        self.assertEqual(planner.snapshot().travel["S1", "office"], 15)
        planner.compare(current)
        self.assertEqual(len(planner.history()), 3)
        self.assertEqual(planner.history()[0]["status"], "approved")
        self.assertIn(("N1-2", 22, True), roster_view(restored, person, "N1"))
        self.assertIn(("S1-1", 15, True), roster_view(restored, person, "S1"))
