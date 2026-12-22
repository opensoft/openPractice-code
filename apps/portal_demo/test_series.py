import json
from tempfile import TemporaryDirectory
from unittest import TestCase

from open_practice.patient_portal.workflows import Held
from portal_model import FlutterPortal
from practice import Practice, select_role
from rounds import Planner, RosterForm, demand
from series import WEEKLY, weekly_preview


class SeriesTests(TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.practice = Practice(folder.name)
        self.ui = FlutterPortal(self.practice)
        self.ui.sign_in("maya")
        self.ui.facility("N1")
        self.initial = demand(self.practice)

    def save(self):
        form = RosterForm(self.practice, self.ui.session, "N1")
        form.apply(self.ui, ["N1-2", "N1-3"], save=True)

    def test_preview_does_not_submit_and_only_appears_for_its_site(self):
        self.assertNotIn(WEEKLY, self.ui.render())
        self.save()
        sections = json.loads(self.ui.render())["sections"]
        card = next(s for s in sections if s["heading"] == WEEKLY)
        self.assertFalse(card["actions"] or card["choices"])
        preview = " ".join(card["lines"])
        self.assertEqual(preview.count("Mon Jan 04, Mon Jan 11, Mon Jan 18 · Fits approved capacity."), 2)
        friday = "Fri Jan 08, Fri Jan 15, Fri Jan 22 · On-demand coverage needs confirmation."
        self.assertEqual(preview.count(friday), 2)
        self.assertIn("do not show actual staff coverage", preview)
        for private in ("N1-1", "N1-4", "demo-", "N2-"):
            self.assertNotIn(private, preview)
        self.ui.facility("N2")
        self.assertNotIn(WEEKLY, self.ui.render())
        self.assertEqual(demand(self.practice), self.initial)

    def test_refreshed_minutes_share_the_window_and_overflow_stays_in_the_draft(self):
        self.save()
        planner = Planner(self.practice, self.practice.login("maya"))
        for i in range(3):
            planner.closeout("N1", i)
        form = RosterForm(self.practice, self.ui.session, "N1")
        preview = " ".join(weekly_preview(form))
        self.assertEqual(preview.count("Fits approved capacity."), 2)
        self.assertEqual(preview.count("No eligible provider has enough time."), 2)
        self.assertEqual(preview.count("On-demand coverage needs confirmation."), 2)
        self.assertEqual(preview.count("22 min"), 6)
        self.assertEqual(demand(self.practice), self.initial)
        form.apply(self.ui, ["N1-2", "N1-3"], save=False)
        self.assertNotIn(WEEKLY, self.ui.render())
        self.assertEqual(demand(self.practice), self.initial | {"N1-2", "N1-3"})

    def test_draft_revision_and_site_are_rechecked(self):
        self.save()
        form = RosterForm(self.practice, self.ui.session, "N1")
        form.apply(self.ui, [], save=True)
        with self.assertRaises(Held):
            weekly_preview(form)
        self.save()
        form = RosterForm(self.practice, self.ui.session, "N1")
        select_role(self.ui.session, "facility", "N2")
        with self.assertRaises(PermissionError):
            weekly_preview(form)
