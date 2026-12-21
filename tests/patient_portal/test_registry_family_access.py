"""Synthetic SQL site from registration to selection and calendar use."""

from concurrent.futures import ThreadPoolExecutor
from tempfile import TemporaryDirectory
from unittest import TestCase

from open_practice.patient_portal.accounts import Member, PortalAccounts
from open_practice.patient_portal.family_intake import Answers, family_forms
from open_practice.patient_portal.registry_family_access import FamilyAccess
from open_practice.patient_portal.registry_family_booking import Choice, FamilyBooking
from open_practice.patient_portal.workflows import Held
from synthetic_site import ALICE, BOB, STAFF, START, Site


class FamilyAccessTests(TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = folder.name
        self.site = Site(self.path)
        self.access = FamilyAccess("A", "west")
        self.accounts = PortalAccounts()
        with self.site.connection() as db:
            self.access.install(db)
            FamilyBooking.install(db)
        for staff, capability in [(STAFF, "review_intake"), ("reviewer", "review_representation")]:
            self.site.change("INSERT INTO grants VALUES(?, 'A', 'west', ?)", staff, capability)
        self.session = self.login()
        forms = family_forms([Member("parent", "self"), Member("child", "dependent")],
                             defaults=Answers(contact="shared", confirmed=True))
        self.parent, self.child = self.session.register_family("A", "submission", forms)
        self.assertEqual((self.parent, self.child), self.session.register_family("A", "submission", forms))
        with self.site.command() as api:
            self.access.match(api, STAFF, self.parent, "a", evidence="match-a")
            self.access.match(api, STAFF, self.child, "b", evidence="match-b")

    def login(self, principal=ALICE):
        return self.access.session(self.accounts, principal, self.site.command, self.site.connection)

    def approve(self, receipt, proof="verified", *, staff="reviewer", scheduling=True):
        with self.site.command() as api:
            return self.access.approve(api, staff, receipt, evidence=proof, scheduling=scheduling,
                                       expires=START + 600)

    def test_link_review_is_distinct_from_new_registration(self):
        ref = self.session.request_link("A", "retry", "form")
        self.assertEqual(self.session.request_link("A", "retry", "form"), ref)
        with self.assertRaises(Held):
            self.session.register_family("A", "retry", (Member("form", "self"),))
        with self.site.command() as api:
            self.assertFalse(self.access.pending(api, STAFF))
            self.assertEqual([p[0] for p in self.access.pending(api, STAFF, purpose="link")], [ref])

    def test_separate_authority_and_evidence_exact_retries(self):
        self.assertEqual(self.session.my_accounts(), ())
        for proof in (self.parent, self.child, "submission", "match-a", "match-b"):
            with self.assertRaises(Held):
                self.approve(self.parent, proof)
        with self.assertRaises(Held):
            self.approve(self.parent, staff=STAFF)
        with ThreadPoolExecutor(3) as pool:
            grants = tuple(pool.map(self.approve, [self.parent] * 3))
        self.assertEqual(len(set(grants)), 1)
        self.assertEqual(self.site.count("family_access"), 1)
        with self.assertRaises(Held):
            self.approve(self.child)
        with self.assertRaises(Held):
            self.approve(self.parent, scheduling=False)
        self.assertEqual(self.site.count("access"), 0)

    def test_reopen_render_select_and_book(self):
        parent = self.approve(self.parent, scheduling=False)
        child = self.approve(self.child, "reviewed-b")
        self.site.change("UPDATE people SET display='<Alice>' WHERE id='a'")
        self.site = Site(self.path, reopen=True)
        self.accounts = PortalAccounts()
        session = self.login()
        self.assertEqual([g.id for g in session.my_accounts()], [parent, child])
        panel = session.patient_panel()
        for expected in ("&lt;Alice&gt;", "View only", "Brett Example", "Scheduling available", "Add patient"):
            self.assertIn(expected, panel)
        for private in ("<Alice>", "reviewed-b", self.parent, "shared"):
            self.assertNotIn(private, panel)
        self.assertEqual(self.login(BOB).my_accounts(), ())
        with self.assertRaises(Held):
            self.login("unverified")
        selection = session.switch(parent)
        with self.assertRaises(PermissionError):
            session.require(selection, "schedule")
        selection = session.switch(child)
        with self.assertRaises(PermissionError):
            session.require(selection, "pay")
        booking = FamilyBooking(self.accounts, "A", "west")
        result = booking.confirm(self.site.command, ALICE, session, selection, "booking",
                                 (Choice("b", child, "second", 1),))
        self.assertEqual(len(result), 1)
        session.logout()
        with self.assertRaises(PermissionError):
            session.patient_panel()

    def test_transfer_never_resurrects_a_match_or_grant(self):
        self.approve(self.parent)
        for office in ("east", "west"):
            self.site.change("UPDATE people SET office=? WHERE practice='A'", office)
        self.assertEqual(self.session.my_accounts(), ())
        with self.assertRaises(Held):
            self.approve(self.child, "new")
        with self.assertRaises(Held):
            self.approve(self.parent)

    def test_revoke_one_and_expire_the_other(self):
        parent = self.approve(self.parent)
        self.approve(self.child, "child-evidence")
        selection = self.session.switch(parent)
        with self.site.command() as api:
            with self.assertRaises(Held):
                self.access.revoke(api, STAFF, parent)
            self.access.revoke(api, "reviewer", parent)
            self.access.revoke(api, "reviewer", parent)
        with self.assertRaises(PermissionError):
            self.session.require(selection, "schedule")
        self.assertEqual(len(self.session.my_accounts()), 1)
        self.site.now += 600
        self.assertEqual(self.session.my_accounts(), ())
