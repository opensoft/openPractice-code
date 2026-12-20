from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from threading import Barrier
from unittest import TestCase

from open_practice.patient_portal.accounts import Member, PortalAccounts, PortalSession


class AccountTests(TestCase):
    def setUp(self):
        self.now = datetime(2027, 1, 11, 9, tzinfo=timezone.utc)
        self.store = PortalAccounts(clock=lambda: self.now)
        self.login = self.store.sign_in("parent", verified=True)
        self.family = [Member("form-1", "self")] + [
            Member(f"form-{n}", "dependent") for n in range(2, 5)
        ]

    def approve(self, request, patient, operations=("view", "schedule"), **kwargs):
        return self.store.approve_patient(
            request, patient, evidence=f"proof-{request}", operations=operations, **kwargs
        )

    def staff(self, actor="parent", worker="employee-1", practice="north"):
        return self.store.add_login(
            actor, practice, "staff", worker, evidence=f"assignment-{practice}",
            operations={"view", "review"}
        )

    def site(self, site, practice="north", org="org-1", **kwargs):
        return self.store.add_login(
            "parent", practice, "facility", org, site=site, evidence=f"membership-{site}",
            operations={"roster", "schedule"}, **kwargs
        )

    def test_requires_verified_actor_and_no_implicit_access(self):
        with self.assertRaises(PermissionError):
            PortalSession(self.store, "parent")
        for verification in ({}, {"verified": False}, {"verified": "true"}, {"verified": 1}):
            with self.subTest(verification=verification), self.assertRaises(PermissionError):
                self.store.sign_in("parent", **verification)
        with self.assertRaises(ValueError):
            self.store.sign_in("", verified=True)
        self.assertEqual(self.login.my_accounts(), ())
        self.assertEqual(self.login.add_choices(), ("patient", "facility", "staff"))
        with self.assertRaises(PermissionError):
            self.login.switch("a-customer-id")
        with self.assertRaises(PermissionError):
            self.login.require(None, "schedule")

    def test_lazy_rights_can_read_existing_grants_without_reentering_the_store_lock(self):
        requests = self.login.register_family("north", "batch", self.family[:2])
        prior = self.approve(requests[0], "p1")

        def reviewed_rights():
            # Fail immediately instead of hanging the suite if iteration moves under the lock.
            self.assertFalse(self.store._lock.locked())
            yield from self.login.my_accounts()[0].operations

        child = self.approve(requests[1], "p2", operations=reviewed_rights())
        staff = self.store.add_login("parent", "north", "staff", "employee-1",
                                     evidence="assignment", operations=reviewed_rights())
        self.assertEqual(child.operations, prior.operations)
        self.assertEqual(staff.operations, prior.operations)

    def test_no_invite_independent_intake_and_retry_after_partial_review(self):
        ids = self.login.register_family("north", "batch", self.family)
        self.assertEqual(len(set(ids)), 4)
        self.assertEqual(self.login.my_accounts(), ())
        with self.assertRaises(PermissionError):
            self.login.switch(ids[0])
        first = self.approve(ids[0], "p1")
        third = self.approve(ids[2], "p3")
        self.assertEqual(self.login.my_accounts(), (first, third))
        self.assertEqual(self.login.register_family("north", "batch", self.family), ids)
        self.assertEqual(self.approve(ids[0], "p1"), first)
        with self.assertRaises(ValueError):
            self.login.register_family("north", "batch", self.family[1:])
        with self.assertRaises(ValueError):
            self.approve(ids[0], "other-patient")
        with self.assertRaises(ValueError):
            self.approve(ids[0], "p1", operations={"view", "pay"})
        with self.assertRaises(ValueError):
            self.approve(ids[1], "p1")
        self.login.switch(first.id)
        with self.assertRaises(PermissionError):
            self.login.require_patients("north", ["p3", "p2"], "schedule")
        self.assertFalse(self.store.decisions[-1].allowed)
        second = self.approve(ids[1], "p2")
        fourth = self.approve(ids[3], "p4")
        self.assertEqual(self.login.require_patients("north", ["p3", "p2"], "schedule"),
                         (third, second))
        self.assertEqual(self.store.decisions[-1].grant_ids, (third.id, second.id))
        self.assertEqual(self.login.require_patients("north", ["p1", "p2", "p3", "p4"],
                                                     "schedule"), (first, second, third, fourth))
        self.assertEqual([g.relationship for g in self.login.my_accounts()],
                         ["self", "dependent", "dependent", "dependent"])

    def test_dependents_only_and_representatives_have_separate_operations(self):
        other = self.store.sign_in("other-parent", verified=True)
        form = [self.family[1]]
        child, = self.login.register_family("north", "batch", form)
        other_child, = other.register_family("north", "batch", form)
        self.assertNotEqual(child, other_child)
        schedule = self.approve(child, "p2", operations={"schedule"})
        pay = self.approve(other_child, "p2", operations={"pay"})
        self.assertEqual(self.login.my_accounts(), (schedule,))
        with self.assertRaises(PermissionError):
            other.switch(schedule.id)
        original = self.login.switch(schedule.id)
        payment = other.switch(pay.id)
        with self.assertRaises(PermissionError):
            self.login.require(original, "pay")
        with self.assertRaises(PermissionError):
            other.require_patients("north", ["p2"], "schedule")
        self.store.revoke(schedule.id)
        self.assertEqual(other.require(payment, "pay"), pay)
        self.assertEqual(self.login.my_accounts(), ())
        with self.assertRaises(ValueError):
            self.approve(child, "p2", operations={"schedule"})

    def test_identical_references_do_not_cross_practice_boundaries(self):
        form = [self.family[0]]
        north, = self.login.register_family("north", "batch", form)
        south, = self.login.register_family("south", "batch", form)
        self.assertNotEqual(north, south)
        first = self.approve(north, "p1")
        second = self.approve(south, "p1", operations={"view"})
        self.login.switch(first.id)
        with self.assertRaises(PermissionError):
            self.login.require_patients("south", ["p1"], "view")
        self.login.switch(second.id)
        with self.assertRaises(PermissionError):
            self.login.require_patients("south", ["p1"], "schedule")
        with self.assertRaises(PermissionError):
            self.login.require_patients("north", ["p1"], "view")

    def test_group_requires_every_grant_and_a_selected_patient(self):
        first, second = self.login.register_family("north", "batch", self.family[:2])
        parent = self.approve(first, "p1")
        self.approve(second, "p2", operations={"view"})
        with self.assertRaises(PermissionError):
            self.login.require_patients("north", ["p1"], "schedule")
        old_selection = self.login.switch(parent.id)
        self.login.switch(parent.id)
        with self.assertRaises(PermissionError):
            self.login.require_patients("north", ["p1"], "schedule", selection=old_selection)
        for group in ([], ["p1", "p1"], "p1"):
            with self.subTest(group=group), self.assertRaises(ValueError):
                self.login.require_patients("north", group, "schedule")
        for group in (["p1", "p2"], ["p1", "unknown"]):
            with self.subTest(group=group), self.assertRaises(PermissionError):
                self.login.require_patients("north", group, "schedule")
        self.login.switch(self.site("west").id)
        with self.assertRaises(PermissionError):
            self.login.require_patients("north", ["p1"], "schedule")

    def test_one_staff_binding_across_assignments_survives_revocation(self):
        first = self.staff()
        second = self.staff(practice="south")
        self.assertEqual(self.login.my_accounts(), (first, second))
        self.assertEqual(first, self.staff())
        self.assertNotIn("staff", self.login.add_choices())
        self.store.revoke(first.id)
        self.store.revoke(second.id)
        self.assertEqual(self.login.my_accounts(), ())
        self.assertNotIn("staff", self.login.add_choices())
        with self.assertRaises(ValueError):
            self.staff(worker="different")
        with self.assertRaises(ValueError):
            self.staff(actor="other")

    def test_concurrent_claims_have_one_winner_in_both_directions(self):
        for claims in [(("a", "s1"), ("b", "s1")), (("c", "s2"), ("c", "s3"))]:
            start = Barrier(2)

            def attempt(args):
                start.wait(timeout=5)
                try:
                    self.staff(*args)
                except ValueError:
                    return False
                return True

            with ThreadPoolExecutor(max_workers=2) as pool:
                self.assertCountEqual(pool.map(attempt, claims), [False, True])

    def test_switch_invalidates_even_after_returning_to_same_staff_account(self):
        worker = self.staff()
        request, = self.login.register_family("north", "batch", self.family[1:2])
        child = self.approve(request, "p2")
        prior = self.login.switch(worker.id)
        selection = self.login.switch(child.id)
        with self.assertRaises(PermissionError):
            self.login.require(selection, "review")
        retry = self.login.switch(worker.id)
        with self.assertRaises(PermissionError):
            self.login.require(prior, "review")
        self.assertEqual(self.login.require(retry, "review"), worker)
        with self.assertRaises(PermissionError):
            self.login.switch("invalid")
        with self.assertRaises(PermissionError):
            self.login.require(retry, "review")

    def test_site_roles_are_scoped_expire_and_revoke_across_open_sessions(self):
        cutoff = self.now + timedelta(minutes=5)
        east = self.site("east", expires_at=cutoff)
        west = self.site("west")
        other = self.site("west", org="org-2")
        south = self.site("west", practice="south")
        selection = self.login.switch(east.id)
        self.assertEqual(self.login.require(selection, "roster").site, "east")
        with self.assertRaises(PermissionError):
            self.login.require(selection, "finance")
        self.now = cutoff
        with self.assertRaises(PermissionError):
            self.login.require(selection, "roster")
        self.assertEqual(self.login.my_accounts(), (west, other, south))
        session = self.store.sign_in("parent", verified=True)
        current = self.login.switch(west.id)
        another = session.switch(west.id)
        with self.assertRaises(PermissionError):
            session.require(current, "roster")
        self.store.revoke(west.id)
        self.assertEqual(self.login.my_accounts(), (other, south))
        with self.assertRaises(PermissionError):
            self.login.require(current, "roster")
        with self.assertRaises(PermissionError):
            session.require(another, "roster")
        with self.assertRaises(ValueError):
            self.site("west")

    def test_reissuing_membership_never_reactivates_old_selection_or_rights(self):
        original = self.site("east")
        previous = self.login.switch(original.id)
        self.store.revoke(original.id)
        replacement = self.store.add_login(
            "parent", "north", "facility", "org-1", site="east",
            evidence="renewal", operations={"roster"}
        )
        self.assertNotEqual(original.id, replacement.id)
        with self.assertRaises(PermissionError):
            self.login.require(previous, "roster")
        selection = self.login.switch(replacement.id)
        with self.assertRaises(PermissionError):
            self.login.require(selection, "schedule")
        self.assertEqual(self.login.require(selection, "roster"), replacement)

    def test_logout_invalidates_session_only(self):
        selected = self.login.switch(self.staff().id)
        self.login.logout()
        for action in (self.login.my_accounts, self.login.add_choices,
                       lambda: self.login.require(selected, "view"),
                       lambda: self.login.register_family("north", "batch", self.family)):
            with self.assertRaises(PermissionError):
                action()
        self.assertEqual(len(self.store.sign_in("parent", verified=True).my_accounts()), 1)

    def test_one_permitted_operation_cannot_mask_an_unauthorized_operation(self):
        request, = self.login.register_family("north", "batch", self.family[:1])
        with self.assertRaises(ValueError):
            self.approve(request, "p1", operations={"view", "manage_coverage"})
        with self.assertRaises(ValueError):
            self.store.add_login("parent", "north", "staff", "employee-1",
                                 evidence="assignment", operations={"review", "pay"})
        self.assertEqual(self.login.my_accounts(), ())
        self.assertIn("staff", self.login.add_choices())

    def test_validation_prevents_assignment_without_trusted_review(self):
        request, = self.login.register_family("north", "batch", self.family[:1])
        for forms in ([], [self.family[0], Member("form-5", "self")], [self.family[1]] * 2):
            with self.assertRaises(ValueError):
                self.login.register_family("north", "invalid", forms)
        with self.assertRaises(ValueError):
            Member("form-5", "guarantor")
        with self.assertRaises(ValueError):
            self.store.approve_patient(request, "p1", evidence="", operations={"view"})
        for kind, site, right in (("patient", None, "view"), ("staff", None, "pay"),
                                  ("facility", None, "schedule"), ("facility", "site", "chart")):
            with self.assertRaises(ValueError):
                self.store.add_login("parent", "north", kind, "x", site=site,
                                     evidence="test", operations={right})
        for expiry in (self.now, self.now.replace(tzinfo=None)):
            with self.assertRaises(ValueError):
                self.site("east", expires_at=expiry)
        self.assertEqual(self.login.my_accounts(), ())
