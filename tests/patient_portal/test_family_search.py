from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from threading import Barrier
from unittest import TestCase

from open_practice.group_scheduling import Block, GroupSchedule, MoveBlock, Visit, Window
from open_practice.patient_portal.accounts import Member, PortalAccounts
from open_practice.patient_portal.family_search import FamilySearch


class FamilySearchTests(TestCase):
    def setUp(self):
        self.now = datetime(2027, 1, 4, 8, tzinfo=timezone.utc)
        self.store = PortalAccounts(clock=lambda: self.now)
        self.user = self.store.sign_in("parent", verified=True)
        self.search = FamilySearch(self.store, "north")
        self.parent = self.approve("parent", "self")
        self.first = self.approve("first")
        self.second = self.approve("second", expires_at=self.now + timedelta(hours=1))
        self.selection = self.user.switch(self.parent.id)
        self.visits = (Visit("first", 20), Visit("second", 30))
        self.day = date(2027, 1, 7)
        self.block = Block("north", "parent", self.day, "clinic", "provider", 540, self.visits)
        self.blocks = (self.block, replace(self.block, provider="another", start=615))

    def approve(self, patient, relationship="dependent", practice="north", rights=("schedule",),
                proof=None, **kwargs):
        proof = proof or "proof-" + patient
        receipt, = self.user.register_family(practice, proof, [Member("form-" + patient, relationship)])
        return self.store.approve_patient(receipt, patient, evidence=proof, operations=rights, **kwargs)

    def prepare(self):
        self.search.prepare(self.user, self.selection, self.blocks)

    def options(self):
        return self.search.options(self.user, self.selection)

    def take(self, index=0):
        return self.search.take(self.user, self.selection, index)

    def test_server_options_preserve_the_chosen_order_and_only_hand_off_one_block(self):
        schedule = GroupSchedule("north", authorize=lambda actor, site, patient: True,
                                 windows=lambda: [Window(self.day, "clinic", "provider", 540, 660)])
        ordered = self.visits[::-1]
        options = schedule.family_options("parent", "clinic", ordered)
        self.search.prepare(self.user, self.selection, options)
        self.assertEqual(self.options(), options)
        self.assertEqual(self.options()[1].visits, ordered)
        self.assertEqual(self.take(1), options[1])
        self.assertEqual(schedule.family_options("parent", "clinic", ordered), options)
        with self.assertRaises(PermissionError):
            self.take(0)
        with self.assertRaises(PermissionError):
            self.options()

    def test_empty_results_require_a_selected_patient_and_cancel_discards_search(self):
        self.prepare()
        self.search.prepare(self.user, self.selection, ())
        self.assertEqual(self.options(), ())
        with self.assertRaises(ValueError):
            self.take()
        self.search.cancel()
        self.search.cancel()
        with self.assertRaises(PermissionError):
            self.options()
        self.store.revoke(self.parent.id)
        with self.assertRaises(PermissionError):
            self.search.prepare(self.user, self.selection, ())

    def test_actor_practice_and_role_cannot_be_mixed(self):
        for changed in (replace(self.block, actor="other"), replace(self.block, practice="south")):
            with self.assertRaises(PermissionError):
                self.search.prepare(self.user, self.selection, (self.block, changed))
        staff = self.store.add_login("parent", "north", "staff", "employee",
                                     evidence="assignment", operations={"schedule"})
        facility = self.store.add_login("parent", "north", "facility", "org", site="A",
                                        evidence="membership", operations={"schedule", "roster"})
        other = self.approve("parent", "self", practice="south")
        for grant in (staff, facility, other):
            self.selection = self.user.switch(grant.id)
            with self.assertRaises(PermissionError):
                self.prepare()

    def test_every_patient_must_allow_scheduling_including_the_active_context(self):
        limited = self.approve("sibling", rights={"view", "balances"})
        for patient in ("sibling", "unlinked"):
            mixed = self.visits + (Visit(patient, 20),)
            block = replace(self.block, visits=mixed)
            with self.assertRaises(PermissionError):
                self.search.prepare(self.user, self.selection, (block,))
        self.selection = self.user.switch(limited.id)
        with self.assertRaises(PermissionError):
            self.prepare()

    def test_regrant_without_switching_context_still_requires_a_new_search(self):
        self.prepare()
        self.store.revoke(self.second.id)
        fresh = self.approve("second", proof="fresh")
        self.assertNotEqual(fresh.id, self.second.id)
        with self.assertRaises(PermissionError):
            self.options()
        with self.assertRaises(PermissionError):
            self.take()
        self.prepare()
        self.assertEqual(self.take(), self.block)

    def test_expiry_after_render_or_withdrawal_before_render_blocks_all_options(self):
        self.prepare()
        self.assertEqual(self.options(), self.blocks)
        self.now = self.second.expires_at
        with self.assertRaises(PermissionError):
            self.take()
        self.blocks = (replace(self.block, visits=self.visits[:1]),)
        self.prepare()
        self.store.revoke(self.first.id)
        with self.assertRaises(PermissionError):
            self.options()

    def test_selection_change_other_session_store_or_logout_cannot_reuse_options(self):
        self.prepare()
        other = self.store.sign_in("parent", verified=True)
        with self.assertRaises(PermissionError):
            self.search.take(other, self.selection, 0)
        self.user.switch(self.first.id)
        with self.assertRaises(PermissionError):
            self.options()
        self.selection = self.user.switch(self.parent.id)
        with self.assertRaises(PermissionError):
            self.take()
        self.prepare()
        self.user.logout()
        with self.assertRaises(PermissionError):
            self.options()
        foreign = PortalAccounts()
        user = foreign.sign_in("parent", verified=True)
        with self.assertRaises(PermissionError):
            self.search.prepare(user, self.selection, self.blocks)

    def test_inconsistent_options_moves_or_mutable_terms_invalidate_prior_results(self):
        visits = self.visits
        move = MoveBlock(**vars(self.block), originals=())
        for bad in (list(self.blocks), (move,), (replace(self.block, visits=list(visits)),),
                    (replace(self.block, visits=()),), (replace(self.block, visits=(visits[0],) * 2),),
                    (self.block, replace(self.block, visits=visits[::-1])),
                    (self.block, replace(self.block, visits=(replace(visits[0], minutes=15), visits[1])))):
            self.prepare()
            with self.subTest(blocks=bad), self.assertRaises(ValueError):
                self.search.prepare(self.user, self.selection, bad)
            with self.assertRaises(PermissionError):
                self.options()

    def test_indices_are_strict_and_only_one_concurrent_selection_succeeds(self):
        self.prepare()
        for index in (-1, 2, True, 0.0, "1"):
            with self.subTest(index=index), self.assertRaises(ValueError):
                self.take(index)
        start = Barrier(2)

        def choose(index):
            start.wait(timeout=5)
            try:
                return self.take(index)
            except PermissionError:
                return None

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(choose, (0, 1)))
        self.assertEqual(results.count(None), 1)
        self.assertTrue(any(chosen in self.blocks for chosen in results))
