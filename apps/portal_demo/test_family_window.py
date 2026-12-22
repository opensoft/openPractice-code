import json
from tempfile import TemporaryDirectory
from unittest import TestCase

from open_practice.patient_portal.workflows import Held
from portal_model import FlutterPortal
from practice import DAYS, FamilyFilter, Practice


class FamilyWindowTests(TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.db = Practice(folder.name)
        self.ui = FlutterPortal(self.db)
        self.ui.sign_in("maya")
        self.members = ["maya", "nia", "eli", "theo"]
        self.ui.register(self.members)
        for step in ("match", "approve"):
            self.db.simulate_review("maya", step, self.members)
        self.ui.family()

    def action(self, label):
        page = json.loads(self.ui.render())
        return next(a["key"] for section in page["sections"] for a in section["actions"] if a["label"] == label)

    def test_filter_before_limit_and_confirm_selected_children(self):
        children = ["nia", "theo"]
        self.ui.act(self.action("Dr. Lake"), children)
        self.ui.act(self.action("Fri, Jan 8"), children)
        self.assertEqual(self.ui.filters.summary(), "Fri, Jan 8 · Dr. Lake")
        self.assertEqual(self.ui.focus, set(children))
        self.assertEqual(len(self.ui.offers), 2)
        for offer in self.ui.offers:
            self.assertEqual(offer.clinician, "Dr. Lake")
            self.assertEqual(offer.ends - offer.starts, 40 * 60)
            self.assertEqual([choice.patient for choice in offer.choices], children)
        self.assertFalse(self.db.appointments(self.ui.session))
        self.ui.act(self.action("Confirm appointments"), [])
        rows = self.db.appointments(self.ui.session)
        self.assertEqual([r["patient"] for r in rows], children)
        self.assertEqual(rows[0]["starts"], int(DAYS[-1].replace(hour=14, minute=30).timestamp()))
        self.assertEqual(rows[0]["ends"], rows[1]["starts"])
        self.assertEqual(self.ui.filters, FamilyFilter())

    def test_empty_result_does_not_widen_preference_or_reuse_old_confirmation(self):
        self.ui.act(self.action("Dr. Aspen"), self.members)
        self.ui.act(self.action("Tue, Jan 5"), self.members)
        self.ui.act(self.action("Confirm appointments"), [])
        self.ui.family()
        self.ui.act(self.action("Tue, Jan 5"), self.members)
        old = self.action("Confirm appointments")
        self.ui.act(self.action("Dr. Aspen"), self.members)
        self.assertFalse(self.ui.offers)
        self.assertIn("No consecutive visits fit", self.ui.message)
        with self.assertRaises(Held):
            self.ui.act(old, [])
        self.ui.act(self.action("Any provider"), self.members)
        self.assertEqual([o.clinician for o in self.ui.offers], ["Dr. Lake"])

    def test_period_filters_all_days_before_limit_without_dropping_the_selected_child(self):
        self.ui.act(self.action("Afternoon"), ["nia"])
        self.assertEqual(len(self.ui.offers), 10)
        self.assertTrue(all(o.clinician == "Dr. Lake" for o in self.ui.offers))
        self.assertEqual(self.ui.offers[-1].starts, int(DAYS[-1].replace(hour=14, minute=30).timestamp()))
        self.ui.act(self.action("Fri, Jan 8"), ["nia"])
        self.ui.act(self.action("Dr. Aspen"), ["nia"])
        self.assertFalse(self.ui.offers)
        self.assertEqual(self.ui.filters.summary(), "Fri, Jan 8 · Dr. Aspen · Afternoon UTC")
        self.ui.act(self.action("Any time"), ["nia"])
        self.assertEqual(len(self.ui.offers), 3)
        self.assertTrue(all(o.clinician == "Dr. Aspen" for o in self.ui.offers))
        self.assertEqual(self.ui.focus, {"nia"})

    def test_whole_group_must_fit_before_noon(self):
        # Start the morning block at 10:30, then shift it a minute later.
        start = int(DAYS[0].replace(hour=9).timestamp())
        for minutes in (90, 1):
            with self.db.connection() as db:
                db.execute("UPDATE slots SET starts=starts+?,ends=ends+? WHERE starts>=? AND starts<?",
                           (minutes * 60, minutes * 60, start, start + 10800))
            self.ui.find(self.members, filters=FamilyFilter(DAYS[0], period="Morning"))
            self.assertEqual(len(self.ui.offers), int(minutes == 90))
        self.ui.find(self.members, filters=FamilyFilter(DAYS[0], period="Afternoon"))
        self.assertEqual([o.clinician for o in self.ui.offers], ["Dr. Lake"])

    def test_invalid_choices_and_unrelated_patients_are_rejected(self):
        for fields in ({"period": "Tonight"}, {"provider": "other"}, {"day": DAYS[0].replace(day=9)}):
            with self.assertRaises(Held):
                FamilyFilter(**fields)
        with self.assertRaises(Held):
            self.ui.act(self.action("Dr. Lake"), ["nia", "jo"])
        self.assertFalse(self.ui.offers)
