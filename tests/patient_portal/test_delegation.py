from dataclasses import asdict
from datetime import datetime, timedelta, timezone
from unittest import TestCase

from open_practice.patient_portal.accounts import Member, PortalAccounts
from open_practice.patient_portal.delegation import Delegation


class DelegationTests(TestCase):
    def setUp(self):
        self.now = datetime(2027, 1, 4, 8, tzinfo=timezone.utc)
        self.end = self.now + timedelta(days=1)
        self.store = PortalAccounts(clock=lambda: self.now)
        self.delegation = Delegation(self.store, "north")
        self.first = self.store.sign_in("adult-a", verified=True)
        self.second = self.store.sign_in("adult-b", verified=True)
        self.schedule = self.approve(self.first, "a", "schedule")
        self.balances = self.approve(self.second, "b", "balances", days=2)
        self.a = self.first.switch(self.schedule.id)
        self.b = self.second.switch(self.balances.id)

    def approve(self, session, ref, operation, days=1, subject="child"):
        return self.delegation.approve(session, subject, submission=ref, evidence="proof-" + ref,
                                       operations={operation}, expires_at=self.now + timedelta(days=days))

    def defer(self):
        return self.delegation.defer(self.first, self.a, "child", "schedule")

    def test_verified_adults_receive_only_the_requested_operation(self):
        d = self.delegation
        for user, selection, grant in ((self.first, self.a, self.schedule),
                                       (self.second, self.b, self.balances)):
            self.assertEqual(user.my_accounts(), (grant,))
            for operation in ("schedule", "balances", "pay", "documents", "view", "intake"):
                if operation in grant.operations:
                    self.assertEqual(d.require(user, selection, "child", operation), grant)
                else:
                    with self.assertRaises(PermissionError):
                        d.defer(user, selection, "child", operation)
                self.assertEqual(d.decisions[-1].allowed, operation in grant.operations)
                self.assertEqual(self.store.decisions[-1].allowed, operation in grant.operations)
        self.assertEqual(self.first.require_patients("north", ["child"], "schedule"), (self.schedule,))
        with self.assertRaises(PermissionError):
            self.second.require_patients("north", ["child"], "schedule")

    def test_summary_contains_only_bound_permission_and_audit_retains_proof(self):
        d = self.delegation
        token = self.defer()
        summary = d.collect(self.first, self.a, token)
        self.assertEqual(asdict(summary), dict(practice="north", subject="child", operation="schedule",
                                               expires_at=self.end))
        self.assertEqual([event.action for event in d.decisions], ["defer", "collect"])
        for event in d.decisions:
            self.assertEqual((event.actor, event.subject, event.practice, event.relationship),
                             ("adult-a", "child", "north", "dependent"))
            self.assertEqual((event.issued_at, event.expires_at, event.at), (self.now, self.end, self.now))
            self.assertEqual((event.grant_id, event.evidence), (self.schedule.id, "proof-a"))
            self.assertEqual(event.operations, {"schedule"})
            self.assertTrue(event.allowed)
            self.assertNotIn(token, str(asdict(event)))

    def test_expiry_is_exclusive_and_independent(self):
        token = self.defer()
        self.now = self.end
        with self.assertRaises(PermissionError):
            self.delegation.require(self.first, self.a, "child", "schedule")
        with self.assertRaises(PermissionError):
            self.delegation.collect(self.first, self.a, token)
        self.assertEqual(self.delegation.decisions[-1].evidence, "proof-a")
        self.assertFalse(self.delegation.decisions[-1].allowed)
        self.assertEqual(self.first.my_accounts(), ())
        self.assertEqual(self.delegation.require(self.second, self.b, "child", "balances"), self.balances)

    def test_revocation_and_reissue_keep_old_request_bound_to_old_evidence(self):
        d = self.delegation
        token = self.defer()
        other = d.defer(self.second, self.b, "child", "balances")
        self.store.revoke(self.schedule.id)
        with self.assertRaises(PermissionError):
            d.collect(self.first, self.a, token)
        with self.assertRaises(ValueError):
            self.approve(self.first, "a", "schedule")
        fresh = self.approve(self.first, "new", "schedule")
        self.a = self.first.switch(fresh.id)
        with self.assertRaises(PermissionError):
            d.collect(self.first, self.a, token)
        self.assertEqual(d.decisions[-1].grant_id, self.schedule.id)
        self.assertEqual(d.decisions[-1].evidence, "proof-a")
        self.assertEqual(d.collect(self.first, self.a, self.defer()).operation, "schedule")
        self.assertEqual(d.collect(self.second, self.b, other).operation, "balances")

    def test_switch_and_logout_invalidate_late_output_without_affecting_other_roles(self):
        d = self.delegation
        token = self.defer()
        staff = self.store.add_login("adult-a", "north", "staff", "child",
                                     evidence="employment", operations={"schedule"})
        staff_selection = self.first.switch(staff.id)
        with self.assertRaises(PermissionError):
            d.require(self.first, staff_selection, "child", "schedule")
        self.assertEqual(self.first.require(staff_selection, "schedule"), staff)
        self.a = self.first.switch(self.schedule.id)
        with self.assertRaises(PermissionError):
            d.collect(self.first, self.a, token)
        token = self.defer()
        self.first.logout()
        with self.assertRaises(PermissionError):
            d.collect(self.first, self.a, token)

    def test_other_actor_session_practice_or_store_cannot_collect(self):
        d = self.delegation
        token = self.defer()
        with self.assertRaises(PermissionError):
            d.collect(self.second, self.b, token)
        self.assertIsNone(d.decisions[-1].evidence)
        again = self.store.sign_in("adult-a", verified=True)
        selection = again.switch(self.schedule.id)
        with self.assertRaises(PermissionError):
            d.collect(again, selection, token)
        south = Delegation(self.store, "south")
        with self.assertRaises(PermissionError):
            south.require(self.first, self.a, "child", "schedule")
        with self.assertRaises(PermissionError):
            south.collect(self.first, self.a, token)
        foreign = PortalAccounts().sign_in("adult-a", verified=True)
        with self.assertRaises(PermissionError):
            d.collect(foreign, self.a, token)
        with self.assertRaises(PermissionError):
            self.approve(foreign, "other", "schedule")
        self.assertEqual(d.collect(self.first, self.a, token).subject, "child")

    def test_existing_dependent_approval_works_only_in_its_selected_context(self):
        receipt, = self.first.register_family("north", "other", [Member("form", "dependent")])
        grant = self.store.approve_patient(receipt, "sibling", evidence="separate",
                                           operations={"schedule"}, expires_at=self.end)
        with self.assertRaises(PermissionError):
            self.delegation.require(self.first, self.a, "sibling", "schedule")
        selected = self.first.switch(grant.id)
        self.assertEqual(self.delegation.require(self.first, selected, "sibling", "schedule"), grant)
        self.assertEqual(self.delegation.decisions[-1].evidence, "separate")

    def test_self_facility_and_undated_permissions_do_not_become_timed_delegations(self):
        actor = self.store.sign_in("third", verified=True)
        own, child = actor.register_family("north", "family",
                                            [Member("own", "self"), Member("child", "dependent")])
        patient = self.store.approve_patient(own, "adult", evidence="self", operations={"schedule"},
                                             expires_at=self.end)
        family = self.store.approve_patient(child, "child", evidence="family", operations={"schedule"})
        site = self.store.add_login("third", "north", "facility", "child", site="east",
                                    evidence="facility", operations={"schedule"}, expires_at=self.end)
        for grant in (patient, family, site):
            selection = actor.switch(grant.id)
            with self.assertRaises(PermissionError):
                self.delegation.defer(actor, selection, grant.subject, "schedule")
            self.assertEqual(actor.require(selection, "schedule"), grant)

    def test_no_implicit_access_or_replay_with_different_rights(self):
        third = self.store.sign_in("guarantor", verified=True)
        with self.assertRaises(PermissionError):
            self.delegation.require(third, self.a, "child", "balances")
        self.assertEqual(self.approve(self.first, "a", "schedule"), self.schedule)
        with self.assertRaises(ValueError):
            self.approve(self.first, "a", "balances")
        with self.assertRaises(ValueError):
            self.approve(third, "a", "balances")
        with self.assertRaises(ValueError):
            self.delegation.approve(third, "child", submission="third", evidence="independent",
                                    operations={"view"}, expires_at=None)
        self.assertEqual(third.my_accounts(), ())
