from datetime import datetime, timedelta, timezone
from unittest import TestCase

from open_practice.patient_portal.accounts import Member, PortalAccounts
from open_practice.patient_portal.family_intake import Answers, family_forms, review_family


class FamilyIntakeTests(TestCase):
    def setUp(self):
        self.store = PortalAccounts()
        self.session = self.store.sign_in("parent", verified=True)
        self.members = [Member("parent-form", "self")] + [
            Member(f"form-{i}", "dependent") for i in range(3)
        ]
        self.subjects = ("parent", "child-a", "child-b", "child-c")
        self.shared = Answers(contact="home", guarantor="adult", confirmed=True)
        self.other = Answers(contact="second-home", confirmed=True)
        self.forms = family_forms(self.members, defaults=self.shared,
                                  overrides={"form-1": self.other})

    def submit(self, forms):
        return self.session.register_family("practice", "submission", forms)

    def review(self, pending, proofs):
        return review_family(self.store, pending, evidence=proofs,
                             operations=iter(("view", "schedule")))

    def test_defaults_and_individual_fields_stay_separate(self):
        self.assertEqual([f.ref for f in self.forms], [m.ref for m in self.members])
        changed = Answers(contact="second-home", guarantor="adult", confirmed=True)
        self.assertEqual([f.answers for f in self.forms],
                         [self.shared, self.shared, changed, self.shared])
        individual = Answers(guarantor="another-adult", confirmed=True)
        forms = family_forms(self.members, overrides={"form-0": individual})
        self.assertEqual(forms[1].answers, individual)
        self.assertEqual(forms[2].answers, Answers())
        self.assertNotIn("second-home", repr(self.forms))
        receipts = self.submit(self.forms)
        self.assertEqual(len(set(receipts)), 4)
        self.assertEqual(self.session.my_accounts(), ())

    def test_confirm_every_supplied_answer_and_limit_overrides_to_selected_members(self):
        for kwargs in (dict(contact="home"), dict(guarantor="adult", confirmed=1),
                       dict(contact=" ", confirmed=True)):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                Answers(**kwargs)
        with self.assertRaises(ValueError):
            family_forms(self.members, overrides={"another": self.other})
        with self.assertRaises(ValueError):
            family_forms(self.members, defaults={"contact": "home"})
        with self.assertRaises(ValueError):
            family_forms(["untyped"])

    def test_exact_retry_preserves_receipts_and_changed_inputs_fail(self):
        receipts = self.submit(self.forms)
        same = family_forms(self.members, defaults=self.shared, overrides={"form-1": self.other})
        self.assertEqual(self.submit(same), receipts)
        no_override = family_forms(self.members, defaults=self.shared)
        changed_defaults = family_forms(self.members, defaults=self.other, overrides={"form-1": self.other})
        for changed in (no_override, changed_defaults):
            with self.assertRaises(ValueError):
                self.submit(changed)
        self.assertEqual(self.submit(self.forms), receipts)
        self.session.logout()
        with self.assertRaises(PermissionError):
            self.submit(self.forms)

    def test_rebuilding_a_composed_form_cannot_drop_a_separate_contact(self):
        with self.assertRaises(ValueError):
            family_forms(self.forms, defaults=self.shared)
        self.assertEqual(self.forms[2].answers.contact, "second-home")

    def test_changing_a_masked_default_still_changes_the_submission(self):
        def forms(defaults):
            return family_forms(self.members[:1], defaults=defaults,
                                overrides={"parent-form": self.shared})

        self.submit(forms(self.other))
        self.assertEqual(forms(None)[0].answers, forms(self.other)[0].answers)
        cleared = forms(None)
        with self.assertRaises(ValueError):
            self.submit(cleared)

    def test_partial_review_holds_only_one_child_and_retries_safely(self):
        pending = dict(zip(self.subjects, self.submit(self.forms)))
        self.assertEqual(self.review(pending, {}), pending)
        proofs = {r: "proof-" + r for person, r in pending.items() if person != "child-b"}
        held = self.review(pending, proofs)
        self.assertEqual(held, {"child-b": pending["child-b"]})
        self.assertEqual(self.review(pending, proofs), held)
        approved = self.session.my_accounts()
        self.assertEqual([g.subject for g in approved], ["parent", "child-a", "child-c"])
        self.session.switch(approved[0].id)
        for operation in ("pay", "balances", "documents"):
            with self.assertRaises(PermissionError):
                self.session.require_patients("practice", ["child-a"], operation)
        with self.assertRaises(PermissionError):
            self.session.require_patients("practice", self.subjects, "schedule")
        self.assertEqual(self.review(held, {pending["child-b"]: "new-proof"}), {})
        group = self.session.require_patients("practice", self.subjects, "schedule")
        self.assertEqual([g.relationship for g in group], ["self"] + ["dependent"] * 3)
        self.assertEqual(tuple(pending.values()), self.submit(self.forms))

    def test_neither_a_retired_nor_a_current_invitation_is_evidence(self):
        receipt, = self.submit(self.forms[:1])
        pending = {"parent": receipt}
        deadline = datetime.now(timezone.utc) + timedelta(hours=1)
        old, current = [self.store.invite_patient("parent", "practice", "parent",
                                                 expires_at=deadline, operations={"view"}) for _ in range(2)]
        for ref in (old, current):
            self.assertEqual(self.review(pending, {receipt: ref}), pending)
            self.assertFalse(self.session.my_accounts())
        grant = self.store.accept_invitation(self.session, current, actor="parent", practice="practice",
                                             patient_id="parent", evidence="independent")
        self.assertEqual(grant.operations, {"view"})

    def test_siblings_cannot_reuse_a_prior_receipt_or_proof_across_reviews(self):
        first, second = self.submit(self.forms[1:3])
        pending = {"child-a": first, "child-b": second}
        held = self.review(pending, {first: "proof-a"})
        self.assertEqual(held, {"child-b": second})
        for wrong in (first, "proof-a"):
            self.assertEqual(self.review(held, {second: wrong}), held)
        self.assertEqual(self.review(pending, {first: "proof-a"}), held)
        self.assertFalse(self.review(held, {second: "proof-b"}))
        other, = self.session.register_family("other", "submission", self.forms[1:2])
        self.assertFalse(self.review({"child-a": other}, {other: "proof-a"}))

    def test_review_checks_evidence_and_operations_before_granting_any_access(self):
        first, second = self.submit(self.forms[:2])
        pending = {"parent": first, "child": second}
        for proofs in ({"unknown": "proof"}, {first: "proof", second: ""},
                       {first: second}, {first: "proof", second: "proof"}):
            with self.subTest(proofs=proofs), self.assertRaises(ValueError):
                self.review(pending, proofs)
        with self.assertRaises(ValueError):
            self.review({"parent": first, "child": first}, {first: "proof"})
        with self.assertRaises(ValueError):
            review_family(self.store, pending, evidence={first: "proof"}, operations={"view", "pay"})
        self.assertEqual(self.session.my_accounts(), ())

    def test_link_and_registration_can_share_queue_without_sharing_proof(self):
        link = self.session.request_link("practice", "submission", "self-form")
        child, = self.submit(self.forms[1:2])
        pending = {"parent": link, "child": child}
        self.assertEqual(self.review(pending, {child: "child-proof"}), {"parent": link})
        grant, = self.session.my_accounts()
        self.assertEqual(grant.subject, "child")
        self.store.revoke(grant.id)
        self.assertEqual(self.review(pending, {child: "child-proof"}), pending)
        self.assertEqual(self.session.my_accounts(), ())

    def test_conflict_does_not_explain_a_hold_or_block_a_later_sibling(self):
        existing, = self.session.register_family("practice", "earlier", [self.members[1]])
        self.store.approve_patient(existing, "child-a", evidence="earlier", operations={"view"})
        pending = dict(zip(self.subjects, self.submit(self.forms)))
        proofs = {pending[person]: "proof-" + person for person in ("child-a", "child-c")}
        held = self.review(pending, proofs)
        self.assertEqual(held, {p: r for p, r in pending.items() if p != "child-c"})
        rights = {g.subject: g.operations for g in self.session.my_accounts()}
        self.assertEqual(rights, {"child-a": {"view"}, "child-c": {"view", "schedule"}})
