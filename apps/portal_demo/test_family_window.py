from datetime import timedelta, timezone
import json
from tempfile import TemporaryDirectory
from unittest import TestCase

from open_practice.patient_portal.workflows import Held
from portal_model import FlutterPortal
from practice import DAYS, FamilyFilter, Practice, schedulable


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

    def test_expand_rechecks_the_whole_range_and_can_book_the_last_block(self):
        refs = ["nia", "eli"]
        for label in ("Wed, Jan 6", "Through Fri, Jan 8", "Move Eli before Nia"):
            self.ui.act(self.action(label), refs)
        self.assertEqual(len(self.ui.offers), 10)
        self.ui.act(self.action("Show more appointments"), refs)
        self.assertEqual(len(self.ui.offers), 12)
        self.assertNotIn("Show more appointments", self.ui.render())
        page = json.loads(self.ui.render())
        keys = [a["key"] for s in page["sections"] for a in s["actions"] if a["label"] == "Confirm appointments"]
        self.ui.act(keys[-1], [])
        rows = self.db.appointments(self.ui.session)
        self.assertEqual([r["patient"] for r in rows], ["eli", "nia"])
        self.assertEqual(rows[0]["starts"], int(DAYS[-1].replace(hour=14, minute=50).timestamp()))
        self.assertEqual(rows[0]["ends"], rows[1]["starts"])

    def test_expand_reruns_availability_and_drops_taken_slots(self):
        refs = ["nia"]
        self.ui.find(refs)
        key = self.action("Show more appointments")
        self.db.verify()
        other = FlutterPortal(self.db)
        other.sign_in("lea")
        family = ["lea", "jo", "finn", "liv"]
        other.register(family)
        for step in ("match", "approve"):
            self.db.simulate_review("lea", step, family)
        other.family()
        other.find(family)
        other.confirm(other.offers[0], "competing-block")
        self.assertFalse(self.db.appointments(self.ui.session))
        self.ui.act(key, refs)
        self.assertEqual(len(self.ui.offers), 20)
        self.assertEqual(self.ui.offers[0].clinician, "Dr. Lake")
        self.ui.act(self.action("Show more appointments"), refs)
        self.assertEqual(len(self.ui.offers), 21)
        self.assertEqual(len({o.starts for o in self.ui.offers}), 21)
        self.ui.act(self.action("Afternoon"), refs)
        self.assertEqual(len(self.ui.offers), 10)

    def test_expand_rejects_changed_selection_and_revocation(self):
        refs = ["nia", "eli"]
        self.ui.find(refs)
        self.ui.act(self.action("Show more appointments"), ["nia"])
        self.assertFalse(self.ui.offers)
        self.assertEqual(self.ui.focus, {"nia"})
        self.ui.find(refs)
        key = self.action("Show more appointments")
        self.db.simulate_revocation("maya", self.db.login("maya"), schedulable(self.ui.session)["eli"])
        with self.assertRaises(Held):
            self.ui.act(key, refs)
        self.assertFalse(self.ui.offers)
        self.assertFalse(self.db.appointments(self.ui.session))

    def test_next_day_skips_partial_availability_and_preserves_order(self):
        for label in ("Afternoon", "Dr. Lake", "Tue, Jan 5", "Move Eli before Nia"):
            self.ui.act(self.action(label), self.members)
        with self.db.connection() as db:
            start = int(DAYS[1].replace(hour=14, minute=30).timestamp())
            self.assertEqual(db.execute("UPDATE slots SET enabled=0 WHERE starts=?", (start,)).rowcount, 1)
        self.ui.act(self.action("Find next available day"), self.members)
        self.assertEqual(self.ui.filters, FamilyFilter(DAYS[2], "Dr. Lake", "Afternoon"))
        offer, = self.ui.offers
        self.assertEqual([c.patient for c in offer.choices], ["maya", "eli", "nia", "theo"])
        self.assertNotIn("No consecutive visits fit", self.ui.render())
        self.assertFalse(self.db.appointments(self.ui.session))
        self.ui.act(self.action("Confirm appointments"), [])
        self.assertEqual(len(self.db.appointments(self.ui.session)), 4)

    def test_next_day_starts_after_the_range_and_preserves_a_child_subset(self):
        refs = ["eli", "theo"]
        self.ui.find(refs, filters=FamilyFilter(DAYS[0], through=DAYS[2]))
        self.ui.act(self.action("Find next available day"), refs)
        self.assertEqual(self.ui.filters, FamilyFilter(DAYS[-1]))
        self.assertTrue(self.ui.offers)
        for offer in self.ui.offers:
            self.assertEqual({c.patient for c in offer.choices}, set(refs))
        self.assertNotIn("Find next available day", self.ui.render())

    def test_next_day_does_not_relax_filters_or_retain_offers_after_access_loss(self):
        filters = FamilyFilter(DAYS[0], "Dr. Lake", "Morning")
        self.ui.find(self.members, filters=filters)
        self.ui.act(self.action("Find next available day"), self.members)
        self.assertFalse(self.ui.offers)
        self.assertEqual(self.ui.filters, filters)
        self.assertIn("No later published day", self.ui.render())
        self.ui.act(self.action("Any time"), self.members)
        key = self.action("Find next available day")
        self.db.simulate_revocation("maya", self.db.login("maya"), schedulable(self.ui.session)["eli"])
        with self.assertRaises(Held):
            self.ui.act(key, self.members)
        self.assertFalse(self.ui.offers)
        self.assertFalse(self.db.appointments(self.ui.session))

    def test_inclusive_range_preserves_order_period_and_provider(self):
        for label in ("Afternoon", "Dr. Lake", "Wed, Jan 6", "Move Eli before Nia", "Through Fri, Jan 8"):
            self.ui.act(self.action(label), self.members)
        self.assertEqual(self.ui.filters.summary(), "Wed, Jan 6 through Fri, Jan 8 · Dr. Lake · Afternoon UTC")
        self.assertEqual([offer.starts for offer in self.ui.offers],
                         [int(day.replace(hour=14).timestamp()) for day in DAYS[1:]])
        for offer in self.ui.offers:
            self.assertEqual([item.patient for item in offer.choices], ["maya", "eli", "nia", "theo"])
        old = self.action("Confirm appointments")
        self.ui.act(self.action("Through Thu, Jan 7"), self.members)
        self.assertEqual(len(self.ui.offers), 2)
        with self.assertRaises(Held):
            self.ui.act(old, [])
        self.assertFalse(self.db.appointments(self.ui.session))

    def test_date_range_reset_and_empty_period_do_not_broaden_results(self):
        for label in ("Wed, Jan 6", "Through Thu, Jan 7", "Dr. Lake", "Morning"):
            self.ui.act(self.action(label), self.members)
        self.assertFalse(self.ui.offers)
        self.ui.act(self.action("Any time"), self.members)
        self.assertEqual(len(self.ui.offers), 2)
        self.ui.act(self.action("Wed, Jan 6"), self.members)
        self.assertEqual(self.ui.filters, FamilyFilter(DAYS[1], "Dr. Lake"))
        self.ui.act(self.action("Through Fri, Jan 8"), self.members)
        self.ui.act(self.action("Any day"), self.members)
        self.assertEqual(self.ui.filters, FamilyFilter(provider="Dr. Lake"))
        self.assertEqual(len(self.ui.offers), 4)

    def test_equivalent_instants_cannot_display_a_different_calendar_day(self):
        west = timezone(-timedelta(hours=5))
        with self.assertRaises(Held):
            FamilyFilter(DAYS[0].astimezone(west), through=DAYS[1])
        with self.assertRaises(Held):
            FamilyFilter(DAYS[0], through=DAYS[1].astimezone(west))

    def test_range_requires_two_published_dates_in_order(self):
        for start, end in ((None, DAYS[1]), (DAYS[1], DAYS[0]), (DAYS[1], DAYS[1]),
                           (DAYS[0], DAYS[0].replace(day=9)), (DAYS[0], "Friday")):
            with self.assertRaises(Held):
                FamilyFilter(start, through=end)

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

    def test_reorder_preserves_filters_and_confirms_revalidated_block(self):
        self.ui.act(self.action("Afternoon"), self.members)
        self.ui.act(self.action("Fri, Jan 8"), self.members)
        self.ui.act(self.action("Move Eli before Nia"), self.members)
        self.assertEqual(self.ui.filters.summary(), "Fri, Jan 8 · Any provider · Afternoon UTC")
        self.assertNotIn("Move Eli before Maya", self.ui.render())
        self.ui.act(self.action("Find appointments"), self.members)
        offer, = self.ui.offers
        order = ["maya", "eli", "nia", "theo"]
        self.assertEqual([c.patient for c in offer.choices], order)
        self.assertFalse(self.db.appointments(self.ui.session))
        self.ui.act(self.action("Confirm appointments"), [])
        rows = self.db.appointments(self.ui.session)
        self.assertEqual([r["patient"] for r in rows], order)
        self.assertEqual(rows[-1]["ends"] - rows[0]["starts"], 90 * 60)
        self.assertFalse(self.ui.visit_order)

    def test_reorder_refuses_changed_members_and_stale_access(self):
        refs = ["nia", "eli"]
        self.ui.find(refs)
        self.ui.act(self.action("Move Eli before Nia"), ["nia"])
        self.assertFalse(self.ui.offers)
        checked = [c["ref"] for c in json.loads(self.ui.render())["sections"][0]["choices"] if c["checked"]]
        self.assertEqual(checked, ["nia"])
        self.ui.act(self.action("Find appointments"), checked)
        self.assertTrue(self.ui.offers)
        self.assertTrue(all([c.patient for c in offer.choices] == ["nia"] for offer in self.ui.offers))
        self.ui.find(refs)
        key = self.action("Move Eli before Nia")
        self.db.simulate_revocation("maya", self.db.login("maya"), schedulable(self.ui.session)["eli"])
        with self.assertRaises(Held):
            self.ui.act(key, refs)
        self.assertFalse(self.ui.offers)
        self.assertFalse(self.db.appointments(self.ui.session))

    def test_reorder_rechecks_availability_and_cannot_add_a_relative(self):
        refs = ["nia", "eli"]
        self.ui.find(refs, filters=FamilyFilter(DAYS[0], "Dr. Aspen"))
        key = self.action("Move Eli before Nia")
        other = FlutterPortal(self.db)
        other.sign_in("maya")
        other.family()
        other.find(self.members, filters=self.ui.filters)
        other.confirm(other.offers[0], "competing-block")
        self.ui.act(key, refs)
        self.assertFalse(self.ui.offers)
        self.assertIn("No consecutive visits fit", self.ui.message)
        for order in (("eli", "eli"), ("eli", "maya"), ("nia", "eli", "theo")):
            with self.assertRaises(Held):
                self.db.search("maya", self.ui.session, refs, order=order)

    def test_invalid_choices_and_unrelated_patients_are_rejected(self):
        for fields in ({"period": "Tonight"}, {"provider": "other"}, {"day": DAYS[0].replace(day=9)}):
            with self.assertRaises(Held):
                FamilyFilter(**fields)
        with self.assertRaises(Held):
            self.ui.act(self.action("Dr. Lake"), ["nia", "jo"])
        self.assertFalse(self.ui.offers)
