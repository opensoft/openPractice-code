from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from unittest import TestCase

from open_practice.patient_portal.relationships import Relationships


class RelationshipTests(TestCase):
    def setUp(self):
        self.now = datetime(2027, 1, 4, 8, tzinfo=timezone.utc)
        self.end = self.now + timedelta(days=1)
        self.allowed = True
        self.checks = []
        self.practice = Relationships("north", clock=lambda: self.now, permitted=self.check)
        self.practice.register_patient("child", guarantor="parent", authority="registration")

    def check(self, practice, party, authority):
        self.checks.append((practice, party, authority))
        return self.allowed

    def authorize(self, task="one", party="child", link="contact", authority="staff"):
        self.practice.authorize_follow_up(task, party, verified_link=link, authority=authority,
                                          expires_at=self.end)

    def test_registration_keeps_guarantor_separate_and_scoped(self):
        r = self.practice
        r.register_patient("child", guarantor="parent", authority="registration")
        r.register_patient("sibling", guarantor="parent", authority="second")
        self.assertEqual(r.roles("child"), {"patient", "customer"})
        self.assertEqual(r.roles("parent"), {"guarantor"})
        self.assertEqual(r.roles("sibling"), r.roles("child"))
        self.assertIsNone(r.status("one"))
        with self.assertRaises(ValueError):
            r.register_patient("child", guarantor="other", authority="registration")
        self.assertFalse(r.roles("other"))
        with self.assertRaises(ValueError):
            r.prospect("parent", stage="lead", authority="crm")
        other = Relationships("south", clock=lambda: self.now)
        self.assertFalse(other.roles("child"))
        other.prospect("child", stage="lead", authority="crm")
        self.assertEqual(other.roles("child"), {"lead"})
        self.assertEqual(r.roles("child"), {"patient", "customer"})

    def test_lead_needs_confirmed_onboarding_and_active_site(self):
        r = self.practice
        for stage in ("lead", "contact", "meeting", "negotiation"):
            r.prospect("alf", stage=stage, authority="crm-" + stage)
            self.assertEqual(r.roles("alf"), {"lead"})
            self.assertFalse(r.serves("alf", "east"))
        start = self.now + timedelta(hours=1)
        terms = dict(starts_at=start, ends_at=self.end, authority="review")
        with self.assertRaises(PermissionError):
            r.onboard("alf", "east", confirmed=1, **terms)
        with self.assertRaises(PermissionError):
            r.onboard("unknown", "east", confirmed=True, **terms)
        with self.assertRaises(ValueError):
            r.onboard("alf", "east", starts_at=start, ends_at=start, authority="review", confirmed=True)
        for _ in range(2):
            r.onboard("alf", "east", confirmed=True, **terms)
        self.assertEqual(r.roles("alf"), {"lead"})
        self.now = start
        self.assertTrue(r.serves("alf", "east"))
        self.assertFalse(r.serves("alf", "west"))
        self.assertEqual(r.roles("alf"), {"facility", "customer"})
        with self.assertRaises(ValueError):
            r.onboard("alf", "east", confirmed=True, starts_at=start, authority="changed")
        with self.assertRaises(ValueError):
            r.register_patient("alf", guarantor="parent", authority="wrong-kind")
        self.now = self.end
        self.assertFalse(r.serves("alf", "east"))
        self.assertFalse(r.roles("alf"))

    def test_outage_rechecks_contact_policy_without_blocking_registration(self):
        r = self.practice
        self.authorize()
        self.assertEqual(r.attempt("one", online=False), "pending")
        self.allowed = False
        r.register_patient("sibling", guarantor="parent", authority="registration-2")
        self.assertIn("patient", r.roles("sibling"))
        self.assertEqual(r.attempt("one", online=True), "restricted")
        self.assertEqual(self.checks, [("north", "child", "staff")] * 3)
        self.allowed = True
        self.assertEqual(r.attempt("one", online=True), "simulated")
        self.assertEqual(r.status("one"), "simulated")
        self.assertNotIn("contact", repr(r.decisions))
        self.assertEqual({d.mapping for d in r.decisions}, {"openCRM.follow-up.v1"})
        self.assertEqual(r.decisions[-1].fields, ("verified_link", "task_reference"))

    def test_withdrawal_during_policy_refresh_wins_over_stale_answer(self):
        def refresh(*_):
            if r.status("one"):
                r.withdraw("one")
            return True

        r = Relationships("north", clock=lambda: self.now, permitted=refresh)
        r.register_patient("child", guarantor="parent", authority="registration")
        r.authorize_follow_up("one", "child", verified_link="contact", authority="staff",
                              expires_at=self.end)
        self.assertEqual(r.attempt("one", online=True), "withdrawn")
        self.assertEqual([d.status for d in r.decisions], ["pending", "withdrawn"])

    def test_withdrawal_is_terminal_even_after_authorization_replay(self):
        r = self.practice
        self.authorize()
        r.attempt("one", online=False)
        r.withdraw("one")
        r.withdraw("one")
        self.authorize()
        self.assertEqual(r.attempt("one", online=True), "withdrawn")
        self.assertEqual([d.status for d in r.decisions], ["pending", "pending", "withdrawn"])

    def test_concurrent_retries_complete_just_once(self):
        r = self.practice
        self.authorize()
        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(lambda _: r.attempt("one", online=True), range(8)))
        self.assertEqual(set(results), {"simulated"})
        self.assertEqual([d.status for d in r.decisions], ["pending", "simulated"])

    def test_missing_or_ambiguous_matches_and_changed_tasks_fail_closed(self):
        with self.assertRaises(PermissionError):
            self.authorize(party="parent")
        with self.assertRaises(ValueError):
            self.authorize(link="")
        self.allowed = False
        with self.assertRaises(PermissionError):
            self.authorize()
        self.allowed = True
        self.authorize()
        self.practice.register_patient("sibling", guarantor="parent", authority="second")
        with self.assertRaises(ValueError):
            self.authorize(task="two", party="sibling")
        with self.assertRaises(ValueError):
            self.authorize(task="two", link="other")
        with self.assertRaises(ValueError):
            self.authorize(authority="changed")
        self.assertIsNone(self.practice.status("two"))
        self.assertEqual(self.practice.status("one"), "pending")

    def test_retry_rechecks_site_and_exclusive_authority_deadline(self):
        r = self.practice
        r.prospect("alf", stage="negotiation", authority="crm")
        with self.assertRaises(PermissionError):
            self.authorize(party="alf")
        stop = self.now + timedelta(hours=1)
        r.onboard("alf", "east", confirmed=True, starts_at=self.now, ends_at=stop, authority="review")
        self.authorize(party="alf")
        self.authorize(task="two", link="other")
        self.now = stop
        self.assertEqual(r.attempt("one", online=True), "restricted")
        self.now = self.end
        self.assertEqual(r.attempt("two", online=True), "expired")
        with self.assertRaises(PermissionError):
            self.authorize(task="late", link="other")
