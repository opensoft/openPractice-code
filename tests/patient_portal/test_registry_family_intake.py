"""The trusted practice owns matching, independent proof and eventual grants."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from tempfile import TemporaryDirectory
from unittest import TestCase

from open_practice.patient_portal.accounts import Member
from open_practice.patient_portal.family_intake import Answers, family_forms
from open_practice.patient_portal.registry_family_intake import RegistryIntake
from open_practice.patient_portal.workflows import Held
from synthetic_site import ALICE, BOB, STAFF, Site


class RegistryIntakeTests(TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = folder.name
        self.site = Site(self.path)
        self.queue = RegistryIntake("A", "west")
        with self.site.connection() as db:
            self.queue.install(db)
        self.site.change("INSERT INTO grants VALUES(?, 'A', 'west', 'review_intake')", STAFF)
        self.forms = family_forms(
            [Member("parent", "self")] + [Member(str(i), "dependent") for i in range(3)],
            defaults=Answers(contact="shared", confirmed=True),
            overrides={"2": Answers(contact="different", confirmed=True)},
        )

    def submit(self, forms=None, actor=ALICE):
        with self.site.command() as api:
            return self.queue.submit(api, actor, "original", self.forms if forms is None else forms)

    def review(self, receipt, patient, proof, staff=STAFF):
        with self.site.command() as api:
            self.queue.match(api, staff, receipt, patient, evidence=proof)

    def test_lost_reply_concurrent_submissions_and_reopened_site(self):
        with ThreadPoolExecutor(3) as workers:
            retries = list(workers.map(lambda _: self.submit(), range(3)))
        self.assertEqual(retries, [retries[0]] * 3)
        self.assertEqual(len(set(retries[0])), 4)
        self.site = Site(self.path, reopen=True)
        self.assertEqual(self.submit(), retries[0])
        self.assertEqual(self.site.count("family_intake"), 4)
        self.assertEqual(self.site.count("invites"), 0)
        self.assertEqual(self.site.count("access"), 0)
        self.assertEqual(self.site.count("people"), 4)

    def test_same_displayed_answers_do_not_allow_a_changed_request(self):
        receipts = self.submit()
        last = replace(self.forms[-1], defaults=Answers(contact="replaced", confirmed=True))
        self.assertEqual(last.answers, self.forms[-1].answers)
        for values in [self.forms[:-1] + (last,), self.forms[::-1], self.forms[1:]]:
            with self.assertRaises(Held):
                self.submit(values)
        self.assertEqual(self.submit(), receipts)
        self.assertTrue(set(self.submit(self.forms[1:], BOB)).isdisjoint(receipts))

    def test_separate_receipts_matching_does_not_grant_access(self):
        first, second, third, fourth = self.submit()
        self.review(first, "a", "proof-1")
        self.review(first, "a", "proof-1")
        self.review(second, "b", "proof-2")
        for request in [(first, "b", "other"), (third, "a", "proof-3"),
                        (fourth, "d", "proof-4"), (fourth, "c", "proof-4")]:
            with self.assertRaises(Held):
                self.review(*request)
        with self.site.command() as api:
            pending = self.queue.pending(api, STAFF)
            self.assertEqual([ref for ref, _ in pending], [third, fourth])
            self.assertEqual(pending[-1][1], self.forms[-1])
        self.assertEqual(self.site.count("access"), 0)
        self.assertEqual(self.submit(), (first, second, third, fourth))

    def test_disabled_or_unverified_and_wrong_reviewer_are_denied(self):
        with self.assertRaises(Held):
            self.submit(actor="unverified")
        receipt = self.submit()[0]
        with self.assertRaises(Held):
            self.review(receipt, "a", "evidence", staff="lead")
        self.site.change("UPDATE practices SET enabled=0 WHERE id='A'")
        with self.assertRaises(Held):
            self.submit()
        with self.site.command() as api, self.assertRaises(Held):
            self.queue.pending(api, STAFF)

    def test_proof_cannot_be_reused_or_be_the_receipt(self):
        first, second, *_ = self.submit()
        self.review(first, "a", "proof")
        for evidence in ("proof", second, first, "original"):
            with self.assertRaises(Held):
                self.review(second, "b", evidence)
