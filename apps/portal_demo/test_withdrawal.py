import json
from tempfile import TemporaryDirectory
from unittest import TestCase

from open_practice.patient_portal.workflows import Held
from portal import PortalUI
from portal_model import FlutterPortal
from practice import Practice, schedulable


class WithdrawalTests(TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = tmp.name
        self.site = Practice(self.path)
        self.ui = FlutterPortal(self.site)
        self.ui.sign_in("maya")
        self.ui.register(["nia", "eli"])

    def test_flutter_withdrawal_against_matched_request_preserves_sibling(self):
        self.site.simulate_review("maya", "match", ["nia", "eli"])
        receipts = self.site.pending("maya")
        body = self.ui.render()
        for receipt in receipts.values():
            self.assertNotIn(receipt, body)
        actions = json.loads(body)["sections"][0]["actions"]
        action = next(a for a in actions if a["label"] == "Withdraw registration for Nia")
        self.ui.act(action["key"], ["eli"])
        self.assertEqual(self.site.pending("maya"), {"eli": receipts["eli"]})
        self.site.simulate_review("maya", "approve", ["eli"])
        self.assertEqual(list(schedulable(self.ui.session)), ["eli"])
        with self.assertRaises(Held):
            self.ui.session.withdraw_registration(receipts["eli"])

    def test_restart_and_new_review_after_matched_withdrawal(self):
        self.site.simulate_review("maya", "match", ["nia"])
        old = self.site.pending("maya")["nia"]
        review = self.ui.review_action("approve", self.site.intake("maya"))
        self.ui.withdraw(old)
        restored = Practice(self.path)
        session = restored.login("maya")
        restored.register("maya", session, ["nia"])
        restored.simulate_review("maya", "match", ["nia"])
        self.assertNotEqual(restored.pending("maya")["nia"], old)
        with self.assertRaises(Held):
            review(["nia"])
        session.withdraw_registration(old)
        self.assertFalse(schedulable(session))
        restored.simulate_review("maya", "approve", ["nia"])
        self.assertEqual(list(schedulable(session)), ["nia"])
        with restored.connection() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM people WHERE id='nia'").fetchone()[0], 1)

    def test_old_registration_form_cannot_recreate_a_withdrawn_request(self):
        other = FlutterPortal(self.site)
        other.sign_in("maya")
        other.navigate(other.intake)
        page = json.loads(other.render())
        key = next(a["key"] for s in page["sections"] for a in s["actions"] if a["label"] == "Register selected")
        self.ui.register(["theo"])
        self.ui.withdraw(self.site.pending("maya")["theo"])
        with self.assertRaises(Held):
            other.act(key, ["theo"])
        self.assertIn("theo", self.site.available("maya"))
        other.registration_action()(["theo"])
        self.assertIn("theo", self.site.pending("maya"))

    def test_stale_session_and_unrelated_family_cannot_withdraw(self):
        receipt = self.site.pending("maya")["nia"]
        self.site.verify()
        other = PortalUI(self.site)
        other.sign_in("lea")
        self.assertNotIn("Nia", other.render())
        with self.assertRaises(Held):
            other.withdraw(receipt)
        session = self.ui.session
        self.ui.sign_out()
        with self.assertRaises(PermissionError):
            session.withdraw_registration(receipt)
        self.assertEqual(self.site.pending("maya")["nia"], receipt)
