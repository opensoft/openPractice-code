import json
import sqlite3
from secrets import token_hex
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from open_practice.patient_portal.workflows import Held
from portal import PortalUI
from portal_model import FlutterPortal
from practice import DAYS, FamilyFilter, Practice, connected, schedulable, select_role


# Raw page assertions include action keys. Use random hex here so keys cannot spell a patient's name.
@patch("portal_model.token_urlsafe", token_hex)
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

    def click(self, prefix):
        sections = json.loads(self.ui.render())["sections"]
        action, = [a for section in sections for a in section["actions"] if a["label"].startswith(prefix)]
        self.ui.act(action["key"], ["maya"])

    def family_snapshot(self):
        self.book(["maya", "eli"], DAYS[0], "Dr. Aspen")
        grant = self.grants["maya"]
        selection = self.ui.session.switch(grant.id)
        anchor, = self.site.upcoming(self.ui.session, selection, grant)
        args = "maya", self.ui.session, selection, grant, anchor
        members, _ = self.site.family_move(*args)
        return args, members

    def test_follow_up_keeps_order_and_original_visits_until_and_after_confirmation(self):
        self.book(["maya", "eli"], DAYS[0], "Dr. Aspen")
        original = self.site.appointments(self.ui.session)
        self.ui.open_visits(self.grants["eli"])
        self.click("Find family follow-up")
        self.assertIn("Your existing visits stay booked", self.ui.render())
        self.assertEqual(self.ui.filters, FamilyFilter(DAYS[1], "Dr. Aspen", through=DAYS[-1]))
        self.assertEqual(self.ui.focus, {"maya", "eli"})
        self.assertTrue(self.ui.offers)
        for offer in self.ui.offers:
            self.assertEqual([c.patient for c in offer.choices], ["maya", "eli"])
            self.assertEqual(offer.clinician, "Dr. Aspen")
            self.assertGreaterEqual(offer.starts, DAYS[1].timestamp())
        self.assertEqual(self.site.appointments(self.ui.session), original)
        self.ui.confirm(self.ui.offers[-1], "follow-up")
        restored = Practice(self.path)
        visits = restored.appointments(restored.login("maya"))
        self.assertEqual(visits[:2], original)
        self.assertEqual([r["patient"] for r in visits[2:]], ["maya", "eli"])
        self.assertEqual(visits[2]["ends"], visits[3]["starts"])

    def test_follow_up_revalidates_the_original_group_before_search(self):
        args, members = self.family_snapshot()
        filters = self.ui.follow_up_window(args[-1])
        self.site.simulate_revocation("maya", self.site.login("maya"), self.grants["eli"])
        self.ui.follow_up(args, members, filters)
        self.assertFalse(self.ui.offers)
        self.assertIn("Family visits changed", self.ui.render())

    def test_follow_up_uses_the_last_day_once_and_never_wraps_to_earlier_days(self):
        self.book(["maya", "eli"], DAYS[-2], "Dr. Lake")
        self.ui.open_visits(self.grants["eli"])
        self.click("Find family follow-up")
        self.assertEqual(self.ui.filters, FamilyFilter(DAYS[-1], "Dr. Lake"))
        self.ui.confirm(self.ui.offers[0], "last")
        self.ui.open_visits(self.grants["eli"])
        page = self.ui.render()
        self.assertEqual(page.count("Find family follow-up"), 1)
        self.assertIn("Later visit", page)

    def test_review_cancel_whole_booking_keeps_separate_visit_after_restart(self):
        self.book(["maya", "eli"], DAYS[0], "Dr. Aspen")
        self.book(["maya"], DAYS[1], "Dr. Lake")
        before = self.site.appointments(self.ui.session)
        self.ui.open_visits(self.grants["eli"])
        self.click("Review family cancellation")
        review = self.ui.render()
        self.assertIn("Cancel all 2 visits?", review)
        self.assertIn("Maya", review)
        self.assertIn("Eli", review)
        self.assertNotIn("Nia", review)
        self.click("Keep family visits")
        self.assertEqual(self.site.appointments(self.ui.session), before)
        self.click("Review family cancellation")
        self.click("Confirm family cancellation")
        self.assertIn("Cancelled 2 family visits.", self.ui.render())
        restored = Practice(self.path)
        self.assertEqual(restored.appointments(restored.login("maya")), before[-1:])

    def test_choose_visits_and_preserve_anchor_after_restart(self):
        self.book(["maya", "eli"], DAYS[0], "Dr. Aspen")
        before = self.site.appointments(self.ui.session)
        self.ui.open_visits(self.grants["eli"])
        self.click("Review family cancellation")
        self.click("Keep Eli")
        self.click("Keep Maya")
        self.assertNotIn("Confirm family cancellation", self.ui.render())
        self.click("Include Maya")
        page = json.loads(self.ui.render())["sections"][0]["lines"][0]
        self.assertIn("Cancel 1 of 2 visits?", self.ui.render())
        self.assertIn("Keep Eli ·", page)
        self.assertIn("Cancel Maya ·", page)
        self.click("Confirm family cancellation")
        self.assertIn("Cancelled 1 family visit.", self.ui.render())
        restored = Practice(self.path)
        self.assertEqual(restored.appointments(restored.login("maya")), before[1:])

    def test_partial_cancellation_binds_selection_and_rechecks_the_whole_receipt(self):
        args, members = self.family_snapshot()

        def cancel(selected):
            return self.site.cancel_family(*args, expected=members, key="part", selected=selected)

        for invalid in ([], ["eli", "eli"], ["nia"], ["maya", "nia"]):
            with self.assertRaises(Held):
                cancel(invalid)
        self.assertTrue(cancel(["eli"]))
        self.assertTrue(cancel(["eli"]))
        for changed in (["maya"], ["eli", "maya"]):
            with self.assertRaises(Held):
                cancel(changed)
        self.assertEqual([r["patient"] for r in self.site.appointments(self.ui.session)], ["maya"])

    def test_revoked_access_to_kept_sibling_stops_partial_cancellation(self):
        args, members = self.family_snapshot()
        self.site.simulate_revocation("maya", self.site.login("maya"), self.grants["eli"])
        self.assertFalse(self.site.cancel_family(*args, expected=members, key="part", selected=["maya"]))
        with self.site.connection() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM visits WHERE state='confirmed'").fetchone()[0], 2)

    def test_stale_unselected_visit_blocks_partial_cancellation(self):
        args, members = self.family_snapshot()
        self.site.cancel_visit(*args, key="one")
        self.assertFalse(self.site.cancel_family(*args, expected=members, key="part", selected=["eli"]))
        self.assertEqual([r["patient"] for r in self.site.appointments(self.ui.session)], ["eli"])

    def test_family_cancel_retry_is_bound_to_all_members_and_permissions(self):
        args, members = self.family_snapshot()
        for _ in range(2):
            self.assertTrue(self.site.cancel_family(*args, expected=members, key="cancel-all"))
        with self.site.connection() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM cancellations").fetchone()[0], 2)
        with self.assertRaises(Held):
            self.site.cancel_family(*args, expected=members[:1], key="cancel-all")
        self.site.simulate_revocation("maya", self.site.login("maya"), self.grants["eli"])
        with self.assertRaises(PermissionError):
            self.site.cancel_family(*args, expected=members, key="cancel-all")

    def test_group_cancel_after_individual_change_leaves_sibling_alone(self):
        args, members = self.family_snapshot()
        self.site.cancel_visit(*args, key="one")
        self.assertFalse(self.site.cancel_family(*args, expected=members, key="all"))
        self.assertEqual([r["patient"] for r in self.site.appointments(self.ui.session)], ["eli"])

    def test_family_cancellation_rechecks_permission_before_writing(self):
        args, members = self.family_snapshot()
        self.site.simulate_revocation("maya", self.site.login("maya"), self.grants["eli"])
        self.assertFalse(self.site.cancel_family(*args, expected=members, key="all"))
        with self.site.connection() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM visits WHERE state='confirmed'").fetchone()[0], 2)

    def test_skipped_cancellation_rolls_back_visits_receipts_and_commands(self):
        args, members = self.family_snapshot()
        before = self.site.appointments(self.ui.session)
        with self.site.connection() as db:
            db.execute("CREATE TRIGGER skip_cancel BEFORE UPDATE ON visits "
                       "WHEN OLD.patient='eli' BEGIN SELECT RAISE(IGNORE); END")
        with self.assertRaises(Held):
            self.site.cancel_family(*args, expected=members, key="cancel-all")
        self.assertEqual(self.site.appointments(self.ui.session), before)
        with self.site.connection() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM cancellations").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT count(*) FROM commands WHERE nonce='cancel-all'").fetchone()[0], 0)

    def test_family_move_is_one_transaction_and_keeps_appointment_identities(self):
        self.book(["maya", "eli"], DAYS[0], "Dr. Aspen")
        original = self.site.appointments(self.ui.session)
        self.ui.open_visits(self.grants["eli"])
        self.click("Move family together")
        page = self.ui.render()
        self.assertIn("Maya", page)
        self.assertIn("Eli", page)
        self.assertNotIn("Nia", page)
        self.click("Keep family visits")
        self.assertEqual(self.site.appointments(self.ui.session), original)
        self.click("Move family together")
        self.click("Move all 2 to Wed, Jan 6 · 14:00")
        self.assertIn("Moved 2 family visits together", self.ui.render())
        restored = Practice(self.path)
        current = restored.appointments(restored.login("maya"))
        self.assertEqual([v["patient"] for v in current], ["maya", "eli"])
        self.assertEqual(current[0]["ends"], current[1]["starts"])
        self.assertTrue(all(v["clinician"] == "Dr. Lake" for v in current))
        with restored.connection() as db:
            self.assertEqual([r[0] for r in db.execute("SELECT count(*) FROM history GROUP BY visit")], [2, 2])
            self.assertEqual(db.execute("SELECT count(*) FROM family_bookings").fetchone()[0], 1)

    def test_family_move_rechecks_every_represented_patient_and_target(self):
        self.book(["maya", "eli"], DAYS[0], "Dr. Aspen")
        grant = self.grants["maya"]
        selection = self.ui.session.switch(grant.id)
        anchor, = self.site.upcoming(self.ui.session, selection, grant)
        args = "maya", self.ui.session, selection, grant, anchor
        members, _ = self.site.family_move(*args)
        _, choices = self.site.family_move(*args, expected=members)
        with self.site.connection() as db:
            db.execute("UPDATE slots SET review=NULL WHERE id=?", (choices[0][1]["id"],))
        before = self.site.appointments(self.ui.session)
        moved, _ = self.site.family_move(*args, expected=members, target=choices[0], key="stale")
        self.assertFalse(moved)
        self.assertEqual(self.site.appointments(self.ui.session), before)
        self.site.simulate_revocation("maya", self.site.login("maya"), self.grants["eli"])
        moved, _ = self.site.family_move(*args, expected=members, target=choices[1], key="revoked")
        self.assertFalse(moved)
        self.ui.open_visits(grant)
        self.assertNotIn("Move family together", self.ui.render())
        with self.site.connection() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM history").fetchone()[0], 2)

    def test_ineligible_sibling_slot_keeps_individual_visit_available(self):
        self.book(["maya", "eli"], DAYS[0], "Dr. Aspen")
        self.ui.open_visits(self.grants["eli"])
        for office, zone in (("Other", "UTC"), ("West", "Bad/Zone")):
            with self.site.connection() as db:
                db.execute("UPDATE slots SET office=?,zone=? WHERE id=(SELECT slot FROM visits WHERE patient='maya')",
                           (office, zone))
            page = self.ui.render()
            self.assertIn("Visits for Eli", page)
            self.assertIn("Move visit", page)
            self.assertIn("Cancel visit", page)
            self.assertNotIn("Move family together", page)
            self.assertNotIn("Maya", page)

    def test_one_group_lookup_per_page_and_invalid_length_hides_only_affected_group(self):
        for day in DAYS[:2]:
            self.book(["maya", "eli"], day, "Dr. Aspen")
        self.ui.open_visits(self.grants["maya"])
        with patch.object(self.site, "_groups", wraps=self.site._groups) as lookup:
            self.assertEqual(self.ui.render().count("Move family together"), 2)
            lookup.assert_called_once()
        for seconds in (None, 0, 61):
            with self.site.connection() as db:
                db.execute("UPDATE slots SET ends=starts+? WHERE id=(SELECT s.id FROM visits v JOIN slots s "
                           "ON v.slot=s.id WHERE v.patient='eli' ORDER BY s.starts LIMIT 1)", (seconds,))
            page = self.ui.render()
            self.assertEqual(page.count("Move family together"), 1)
            self.assertEqual(page.count("Cancel visit"), 2)

    def test_unknown_cutoff_leaves_only_that_appointment_read_only(self):
        for day in DAYS[:2]:
            self.book(["maya", "eli"], day, "Dr. Aspen")
        self.ui.open_visits(self.grants["maya"])
        with self.site.connection() as db:
            db.execute("UPDATE slots SET cutoff=NULL WHERE id=(SELECT s.id FROM visits v JOIN slots s "
                       "ON v.slot=s.id WHERE v.patient='maya' ORDER BY s.starts LIMIT 1)")
        first, later = json.loads(self.ui.render())["sections"]
        self.assertFalse(first["actions"])
        self.assertIn("Move family together", str(later["actions"]))
        self.assertIn("Cancel visit", str(later["actions"]))

    def test_failed_second_write_keeps_both_original_visits_and_history(self):
        self.book(["maya", "eli"], DAYS[0], "Dr. Aspen")
        before = self.site.appointments(self.ui.session)
        self.ui.open_visits(self.grants["eli"])
        self.click("Move family together")
        with self.site.connection() as db:
            db.execute("CREATE TRIGGER reject_second BEFORE UPDATE ON visits "
                       "WHEN OLD.patient='eli' BEGIN SELECT RAISE(ABORT, 'held'); END")
        with self.assertRaises(sqlite3.IntegrityError):
            self.click("Move all 2 to Wed, Jan 6 · 14:00")
        self.assertEqual(self.site.appointments(self.ui.session), before)
        with self.site.connection() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM history").fetchone()[0], 2)
            self.assertEqual(db.execute("SELECT count(*) FROM visits WHERE version=1").fetchone()[0], 2)

    def test_skipped_second_write_rolls_back_both_visits_and_history(self):
        self.book(["maya", "eli"], DAYS[0], "Dr. Aspen")
        before = self.site.appointments(self.ui.session)
        self.ui.open_visits(self.grants["eli"])
        self.click("Move family together")
        with self.site.connection() as db:
            commands = list(db.execute("SELECT * FROM commands ORDER BY patient,nonce"))
            db.execute("CREATE TRIGGER skip_second BEFORE UPDATE ON visits "
                       "WHEN OLD.patient='eli' BEGIN SELECT RAISE(IGNORE); END")
        with self.assertRaises(Held):
            self.click("Move all 2 to Wed, Jan 6 · 14:00")
        self.assertEqual(self.site.appointments(self.ui.session), before)
        with self.site.connection() as db:
            self.assertEqual(list(db.execute("SELECT * FROM commands ORDER BY patient,nonce")), commands)
            self.assertEqual(db.execute("SELECT count(*) FROM history").fetchone()[0], 2)
            self.assertEqual(db.execute("SELECT count(*) FROM visits WHERE version=1").fetchone()[0], 2)

    def test_partial_group_cannot_be_moved_after_an_individual_change(self):
        self.book(["maya", "eli"], DAYS[0], "Dr. Aspen")
        self.ui.open_visits(self.grants["eli"])
        self.click("Move family together")
        other = PortalUI(self.site)
        other.sign_in("maya")
        g = schedulable(other.session)["maya"]
        active = other.session.switch(g.id)
        row, = self.site.upcoming(other.session, active, g)
        self.site.cancel_visit("maya", other.session, active, g, row, "cancel-other")
        page = self.ui.render()
        self.assertIn("Family visits or available times changed", page)
        self.assertNotIn("Maya", page)
        self.assertNotIn("Move family together", page)

    def test_move_preserves_family_and_visit_identity_and_reopens_original_time(self):
        self.book(["maya", "eli"], DAYS[0], "Dr. Aspen")
        before = self.site.appointments(self.ui.session)
        grant = self.grants["eli"]
        original, = self.site.upcoming(self.ui.session, self.ui.session.switch(grant.id), grant)
        self.ui.open_visits(grant)
        self.click("Move visit")
        page = self.ui.render()
        self.assertNotIn("Maya", page)
        self.assertNotIn(original["thread"], page)
        self.assertNotIn("Confirm move to Wed, Jan 6 · 09:00", page)
        self.click("Keep visit")
        self.assertEqual(self.site.appointments(self.ui.session), before)
        self.click("Move visit")
        self.click("Confirm move to Wed, Jan 6 · 14:30")
        restored = Practice(self.path)
        session = restored.login("maya")
        grant = connected(session.my_accounts())["eli"]
        moved, = restored.upcoming(session, session.switch(grant.id), grant)
        self.assertEqual((moved["thread"], moved["version"]), (original["thread"], original["version"] + 1))
        self.assertEqual(moved["clinician"], "Dr. Lake")
        self.assertEqual(restored.appointments(session)[:1], before[:1])
        with restored.connection() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM history").fetchone()[0], 3)
        self.ui.family()
        self.ui.find(["eli"], filters=FamilyFilter(DAYS[0], "Dr. Aspen"))
        self.assertEqual(self.ui.offers[0].starts, original["starts"])

    def test_move_needs_an_explicit_no_review_target(self):
        self.book(["eli"], DAYS[0], "Dr. Aspen")
        grant = self.grants["eli"]
        before = self.site.appointments(self.ui.session)
        args = "maya", self.ui.session, self.ui.session.switch(grant.id), grant
        row, = self.site.upcoming(*args[1:])
        target = self.site.move_options(*args, row)[0]
        for flag in (None, 1):
            with self.site.connection() as db:
                db.execute("UPDATE slots SET review=? WHERE id=?", (flag, target["id"]))
            choices = self.site.move_options(*args, row)
            self.assertNotIn(target["id"], [s["id"] for s in choices])
            self.assertIsNone(self.site.move_options(*args, row, target=target, key="review"))
            self.assertEqual(self.site.appointments(self.ui.session), before)

    def test_changed_target_or_lost_grant_cannot_move_a_visit(self):
        self.book(["eli"], DAYS[0], "Dr. Aspen")
        grant = self.grants["eli"]
        before = self.site.appointments(self.ui.session)
        args = "maya", self.ui.session, self.ui.session.switch(grant.id), grant
        row, = self.site.upcoming(*args[1:])
        target = self.site.move_options(*args, row)[0]
        with self.site.connection() as db:
            db.execute("UPDATE slots SET revision=revision+1 WHERE id=?", (target["id"],))
        self.assertIsNone(self.site.move_options(*args, row, target=target, key="changed"))
        self.assertEqual(self.site.appointments(self.ui.session), before)
        target = self.site.move_options(*args, row)[0]
        self.site.simulate_revocation("maya", self.site.login("maya"), grant)
        with self.assertRaises(PermissionError):
            self.site.move_options(*args, row, target=target, key="revoked")
        with self.site.connection() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM history").fetchone()[0], 1)

    def test_move_race_returns_to_current_visit_without_losing_booking(self):
        self.book(["eli"], DAYS[0], "Dr. Aspen")
        self.ui.open_visits(self.grants["eli"])
        self.click("Move visit")
        actions = json.loads(self.ui.render())["sections"][0]["actions"]
        key = next(a["key"] for a in actions if a["label"].startswith("Confirm move to Wed, Jan 6 · 09:30"))
        other = FlutterPortal(self.site)
        other.sign_in("maya")
        other.family()
        other.find(["eli"], filters=FamilyFilter(DAYS[1], "Dr. Aspen"))
        other.confirm(other.offers[0], "race")
        before = self.site.appointments(self.ui.session)
        self.ui.act(key, [])
        self.assertIn("Time or visit changed", self.ui.render())
        self.assertEqual(self.site.appointments(self.ui.session), before)
        self.assertEqual(len(before), 2)

    def test_cancel_only_the_reviewed_child_visit_and_reopen_its_slot(self):
        self.book(["maya", "eli"], DAYS[0], "Dr. Aspen")
        before = self.site.appointments(self.ui.session)
        self.ui.open_visits(self.grants["eli"])
        self.click("Cancel visit")
        self.assertNotIn("Maya", self.ui.render())
        self.click("Keep visit")
        self.assertEqual(self.site.appointments(self.ui.session), before)
        self.click("Cancel visit")
        self.click("Confirm cancellation")
        self.assertIn("No upcoming confirmed appointments", self.ui.render())
        restored = Practice(self.path)
        user = FlutterPortal(restored)
        user.sign_in("maya")
        self.assertEqual(restored.appointments(user.session), before[:1])
        user.family()
        user.find(["eli"], filters=FamilyFilter(DAYS[0], "Dr. Aspen"))
        self.assertEqual(user.offers[0].starts, before[1]["starts"])
        with restored.connection() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM history").fetchone()[0], 2)

    def test_cancel_replay_requires_current_grant_and_records_only_one_outcome(self):
        self.book(["maya", "eli"], DAYS[0], "Dr. Aspen")
        grant = self.grants["eli"]
        active = self.ui.session.switch(grant.id)
        row, = self.site.upcoming(self.ui.session, active, grant)
        args = "maya", self.ui.session, active, grant, row, "one-request"
        for _ in range(2):
            self.site.cancel_visit(*args)
        with self.site.connection() as db:
            event, = db.execute("SELECT actor,visit FROM cancellations")
            self.assertEqual((event["actor"], event["visit"]), (self.ui.session._actor, row["thread"]))
        self.site.simulate_revocation("maya", self.site.login("maya"), grant)
        with self.assertRaises(PermissionError):
            self.site.cancel_visit(*args)

    def test_other_browser_cancels_before_refresh(self):
        self.book(["maya", "eli"], DAYS[0], "Dr. Aspen")
        self.ui.open_visits(self.grants["eli"])
        self.click("Cancel visit")
        self.assertIn("Confirm cancellation", self.ui.render())
        other = self.site.login("maya")
        grant = schedulable(other)["eli"]
        active = other.switch(grant.id)
        row, = self.site.upcoming(other, active, grant)
        self.site.cancel_visit("maya", other, active, grant, row, "other-browser")
        refreshed = json.loads(self.ui.render())
        self.assertEqual(refreshed["heading"], "Visits for Eli")
        self.assertIn("This visit changed", refreshed["message"])
        self.assertIn("No upcoming confirmed appointments", str(refreshed))
        self.assertNotIn("Confirm cancellation", self.ui.render())
        with self.site.connection() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM cancellations").fetchone()[0], 1)

    def test_recheck_access_and_revision_during_cancellation(self):
        self.book(["maya", "eli"], DAYS[0], "Dr. Aspen")
        self.ui.open_visits(self.grants["eli"])
        self.click("Cancel visit")
        confirm = json.loads(self.ui.render())["sections"][0]["actions"][-1]["key"]
        with self.site.connection() as db:
            db.execute("UPDATE visits SET version=version+1 WHERE patient='eli'")
        with self.assertRaises(Held):
            self.ui.act(confirm, [])
        refreshed = json.loads(self.ui.render())
        self.assertEqual(refreshed["heading"], "Visits for Eli")
        self.assertIn("This visit changed", refreshed["message"])
        self.assertNotIn("Confirm cancellation", str(refreshed))
        self.click("Cancel visit")
        confirm = json.loads(self.ui.render())["sections"][0]["actions"][-1]["key"]
        select_role(self.ui.session, "facility", "N1")
        with self.assertRaises(PermissionError):
            self.ui.act(confirm, [])
        self.assertEqual(len(self.site.appointments(self.ui.session)), 2)

    def test_review_required_or_closed_slot_cannot_be_cancelled(self):
        self.book(["eli"], DAYS[0], "Dr. Aspen")
        grant = self.grants["eli"]
        active = self.ui.session.switch(grant.id)
        row, = self.site.upcoming(self.ui.session, active, grant)
        for review, cutoff in ((1, row["cutoff"]), (0, 0)):
            with self.site.connection() as db:
                db.execute("UPDATE slots SET review=?,cutoff=? WHERE id=?", (review, cutoff, row["slot"]))
            with self.assertRaises(Held):
                self.site.cancel_visit("maya", self.ui.session, active, grant, row, "stale")
            self.assertNotIn("Cancel visit", str(self.ui.patient_visits(active, grant)))
        self.assertEqual(len(self.site.appointments(self.ui.session)), 1)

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
