from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from threading import Barrier
from unittest import TestCase

from open_practice.patient_portal.accounts import Member, PortalAccounts


class EnrollmentTests(TestCase):
    def setUp(self):
        self.now = datetime(2027, 1, 11, 9, tzinfo=timezone.utc)
        self.store = PortalAccounts(clock=lambda: self.now)
        self.session = self.store.sign_in("maya", verified=True)
        self.deadline = self.now + timedelta(hours=1)

    def invite(self, operations=("view",), **changes):
        scope = dict(actor="maya", practice="north", patient_id="patient-1",
                     expires_at=self.deadline)
        return self.store.invite_patient(operations=operations, **(scope | changes))

    def accept(self, token, **changes):
        proof = dict(session=self.session, actor="maya", practice="north",
                     patient_id="patient-1", evidence="verified-proof")
        return self.store.accept_invitation(reference=token, **(proof | changes))

    def test_link_receipt_is_private_idempotent_and_scoped(self):
        args = ("north", "attempt", "form")
        receipt = self.session.request_link(*args)
        self.assertEqual(self.session.request_link(*args), receipt)
        with self.assertRaises(ValueError):
            self.session.request_link("north", "attempt", "another-form")
        other = self.store.sign_in("other", verified=True)
        registration, = self.session.register_family("north", "attempt", [Member("form", "self")])
        self.assertEqual(len({receipt, registration, other.request_link(*args),
                              self.session.request_link("south", "attempt", "form")}), 4)
        self.assertEqual(self.session.my_accounts(), ())
        with self.assertRaises(PermissionError):
            self.session.switch(receipt)
        self.session.logout()
        with self.assertRaises(PermissionError):
            self.session.request_link(*args)

    def test_link_needs_separate_review_and_cannot_elevate_on_retry(self):
        receipt = self.session.request_link("north", "attempt", "form")
        approve = self.store.approve_patient
        for insufficient in ("", receipt):
            with self.assertRaises(ValueError):
                approve(receipt, "patient-1", evidence=insufficient, operations={"view"})
        self.assertEqual(self.session.my_accounts(), ())
        grant = approve(receipt, "patient-1", evidence="review", operations={"view"})
        self.assertEqual(self.session.my_accounts(), (grant,))
        self.assertEqual((grant.practice, grant.subject, grant.relationship),
                         ("north", "patient-1", "self"))
        self.assertEqual(approve(receipt, "patient-1", evidence="review", operations={"view"}), grant)
        with self.assertRaises(ValueError):
            approve(receipt, "patient-1", evidence="review", operations={"view", "schedule"})
        with self.assertRaises(ValueError):
            self.accept(self.invite({"view", "schedule"}))
        self.assertEqual(self.session.my_accounts(), (grant,))

    def test_review_retires_old_invitation_even_after_revocation_or_expiry(self):
        other = self.invite(practice="south")
        for end in ("revoke", "expire"):
            token = self.invite()
            receipt = self.session.request_link("north", end, "intake")
            grant = self.store.approve_patient(
                receipt, "patient-1", evidence="review-" + end, operations={"view"},
                expires_at=self.now + timedelta(minutes=5))
            with self.assertRaises(ValueError):
                self.invite()
            if end == "revoke":
                self.store.revoke(grant.id)
            else:
                self.now += timedelta(minutes=5)
            with self.assertRaises(PermissionError):
                self.accept(token)
        self.assertEqual(self.accept(other, practice="south").practice, "south")
        self.assertEqual(self.accept(self.invite()).practice, "north")

    def test_wrong_scope_or_missing_proof_does_not_spend_invitation(self):
        token = self.invite()
        other = self.store.sign_in("other", verified=True)
        foreign = PortalAccounts().sign_in("maya", verified=True)
        closed = self.store.sign_in("maya", verified=True)
        closed.logout()
        for changes in (dict(session=other), dict(actor="other", session=other),
                        dict(session=foreign), dict(session=closed), dict(practice="south"),
                        dict(patient_id="patient-2"), dict(evidence=token)):
            with self.subTest(changes=changes), self.assertRaises(PermissionError):
                self.accept(token, **changes)
        with self.assertRaises(ValueError):
            self.accept(token, evidence="")
        self.assertEqual(other.my_accounts(), ())
        self.assertEqual(self.session.my_accounts(), ())
        grant = self.accept(token)
        self.assertEqual(self.session.my_accounts(), (grant,))

    def test_invite_freezes_operations_and_rejects_mixed_rights(self):
        operations = {"view"}
        token = self.invite(operations)
        operations.add("schedule")
        for invalid in (set(), {"view", "review"}):
            with self.assertRaises(ValueError):
                self.invite(invalid)
        grant = self.accept(token)
        selection = self.session.switch(grant.id)
        self.assertEqual(self.session.require(selection, "view"), grant)
        with self.assertRaises(PermissionError):
            self.session.require(selection, "schedule")

    def test_deadline_is_exclusive_and_invitation_cannot_be_predated(self):
        with self.assertRaises(ValueError):
            self.invite(expires_at=self.now)
        token = self.invite()
        self.now -= timedelta(seconds=1)
        with self.assertRaises(PermissionError):
            self.accept(token)
        self.now = self.deadline
        with self.assertRaises(PermissionError):
            self.accept(token)
        self.assertEqual(self.session.my_accounts(), ())

    def test_reissue_and_revocation_only_affect_current_practice_invitation(self):
        south = self.invite(practice="south")
        old = self.invite()
        current = self.invite()
        with self.assertRaises(PermissionError):
            self.accept(old)
        self.store.revoke_invitation(old)
        self.store.revoke_invitation(south)
        self.store.revoke_invitation(south)
        with self.assertRaises(PermissionError):
            self.accept(south, practice="south")
        self.assertEqual(self.accept(current).practice, "north")

    def test_correcting_recipient_invalidates_original_even_for_original_actor(self):
        original = self.invite()
        corrected = self.invite(actor="corrected")
        with self.assertRaises(PermissionError):
            self.accept(original)
        with self.assertRaises(PermissionError):
            self.accept(corrected)
        other = self.store.sign_in("corrected", verified=True)
        grant = self.accept(corrected, actor="corrected", session=other)
        self.assertEqual(other.my_accounts(), (grant,))
        self.assertEqual(self.session.my_accounts(), ())

    def test_concurrent_redemption_consumes_once_and_never_restores_revoked_access(self):
        token = self.invite()
        ready = Barrier(2)

        def redeem(n):
            ready.wait(timeout=5)
            try:
                return self.accept(token, evidence=f"proof-{n}")
            except PermissionError:
                return None

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(redeem, (1, 2)))
        self.assertEqual(results.count(None), 1)
        grant, = self.session.my_accounts()
        self.assertIn(grant, results)
        self.store.revoke(grant.id)
        with self.assertRaises(PermissionError):
            self.accept(token, evidence="fresh-proof")
        self.assertEqual(self.session.my_accounts(), ())
