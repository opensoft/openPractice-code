"""Registry own-record review rules with synthetic roster evidence."""

from dataclasses import replace
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

import open_practice
import open_practice.registry as registry
from open_practice.registry.authority import AuthorityMember, route_own_review

# Restore package attributes too. Otherwise coverage can keep a different ApiFault class.
with patch.dict(vars(open_practice)), patch.dict(vars(registry)), patch.dict("sys.modules", {"frappe": Mock()}):
    from open_practice.registry import reviews


PROPOSER = AuthorityMember("staff", "covered-party", "human", ("front_desk",), act_role="front_desk")
REVIEWER = AuthorityMember("peer", "peer-party", "human", ("manager",), act_role="manager")
ACCOUNTANT = AuthorityMember("accountant", "accountant-party", "human", ("outside_accountant",),
                             accountant=True)
FRONT_DESK = AuthorityMember("observer", "observer-party", "human", ("front_desk",))


class OwnRecordAuthorityTests(TestCase):
    def test_guarantor_proposal_uses_only_the_guarantor_command(self):
        proposal = {
            "practice_id": "practice", "kind": "own_record", "reason_code": "request_guarantor_change",
            "proposed_action": {
                "patient_id": "patient", "expected_revision": "revision", "fact_kind": "guarantor_assignment",
                "action": "create", "effective_on": "2025-01-01", "values": {"relationship": "self"},
            },
        }
        _, command = reviews.parse_proposal(proposal)
        self.assertEqual(command["fact_kind"], "guarantor_assignment")
        for reason in ("request_coverage_change", "refund"):
            with self.assertRaisesRegex(reviews.ApiFault, "invalid_request"):
                reviews.parse_proposal({**proposal, "reason_code": reason})
        with self.assertRaisesRegex(reviews.ApiFault, "action_held"):
            reviews.parse_proposal({**proposal, "proposed_action": {
                **proposal["proposed_action"], "review_id": "borrowed-approval",
            }})

    def test_guarantor_review_uses_the_same_practice_grant_precedence_as_authorization(self):
        bindings = [SimpleNamespace(name="staff", user="staff-user", party_id="staff-party",
                                    actor_kind="human", sponsor_roster=None)]
        grants = [SimpleNamespace(roster_binding="staff", role=role, office=office,
                                  capability="patient.guarantor.update")
                  for role, office in (("office_staff", "office"), ("practice_manager", None))]
        db = Mock()
        data = {"Registry Roster Binding": bindings, "Registry Staff Grant": grants, "User": [("staff-user",)]}
        db.get_values.side_effect = lambda doctype, *args, **kwargs: data[doctype]
        with patch.object(reviews, "frappe", SimpleNamespace(db=db)), patch.object(
            reviews.guarantors, "affected_parties", return_value={"staff-party"},
        ), patch.object(reviews.same_person, "protected_members", return_value={"staff-party"}):
            route = reviews._route("practice", "office", "staff", "staff-party",
                                   scope={"patient": "staff-party"}, proposer_role="practice_manager", proposer_office=None)
            self.assertEqual(route.mode, "awaiting_accountant")
            with self.assertRaisesRegex(reviews.ApiFault, "action_held"):
                reviews._route("practice", "office", "staff", "staff-party",
                               scope={"patient": "staff-party"}, proposer_role="office_staff", proposer_office=None)

    def test_guarantor_proposal_cannot_move_to_another_recorded_role(self):
        review = SimpleNamespace(practice="practice", proposal_event="event", name="review", patient="patient",
                                 subject_party="party", purpose=reviews.GUARANTOR_PURPOSE, intent_digest="digest",
                                 proposer_roster="staff", proposer_role="other-role")
        data = {"proposed_action": {}, "guarantor_scope": {}, "proposer_roster": "staff", "proposer_role": "verified-role"}
        tokens = Mock()
        tokens.fingerprint.return_value = "digest"
        with patch.object(reviews.audit, "read_own_proposal", return_value=(data, None)):
            with self.assertRaisesRegex(reviews.audit.AuditUnavailable, "authority failed verification"):
                reviews._proposal_data(review, tokens)
            review.proposer_role = "verified-role"
            self.assertEqual(reviews._proposal_data(review, tokens), {**data, "proposer_office": None})

    def test_coverage_reads_the_original_actor_and_role_from_the_signed_event(self):
        review = SimpleNamespace(practice="practice", proposal_event="event", name="review", patient="patient",
                                 subject_party="party", purpose=None, intent_digest="digest",
                                 proposer_roster="staff", proposer_role="front_desk")
        tokens = Mock()
        tokens.fingerprint.return_value = "digest"
        data = {"proposed_action": {}, "subject_role": "patient"}
        with patch.object(reviews.audit, "read_own_proposal", return_value=(data, None)) as read:
            self.assertEqual(reviews._proposal_data(review, tokens), {**data, "proposer_office": None})
        read.assert_called_once_with(review)

    def test_coverage_uses_the_same_practice_role_as_the_proposal(self):
        bindings = [SimpleNamespace(name="staff", user="user", party_id="self", actor_kind="human",
                                    sponsor_roster=None)]
        grants = [SimpleNamespace(roster_binding="staff", role=role, office=office, capability=reviews.CAPABILITY)
                  for role, office in (("front_desk", "office"), ("manager", None))]
        db = Mock()
        db.get_values.side_effect = lambda kind, *a, **kw: {
            "Registry Roster Binding": bindings, "Registry Staff Grant": grants, "User": [("user",)],
        }[kind]
        with patch.object(reviews, "frappe", SimpleNamespace(db=db)), patch.object(
            reviews.same_person, "protected_members", return_value={"self"},
        ):
            route = reviews._route("practice", "office", "staff", "self", proposer_role="manager", proposer_office=None)
            self.assertEqual(route.mode, "awaiting_accountant")
            grants.pop()
            with self.assertRaisesRegex(reviews.ApiFault, "action_held"):
                reviews._route("practice", "office", "staff", "self", proposer_role="manager", proposer_office=None)

    def test_coverage_queue_detail_and_commit_recheck_the_original_role(self):
        review = SimpleNamespace(name="review", practice="practice", office="office", patient="patient",
                                 state="pending", revision="rev", due_at=reviews.review_due(), purpose=None,
                                 proposer_roster="staff", proposer_role="front_desk", subject_party="covered-party")
        actor = SimpleNamespace(practice_id="practice", office_id="office", roster_id="staff", role="front_desk")
        api = Mock()
        api.get_all.return_value = [review]
        apply_change = Mock()
        with (
            patch.object(reviews, "frappe", api),
            patch.object(reviews, "authority_roster") as roster,
            patch.object(reviews.audit, "own_review_offices", return_value={"review": None}),
            patch.object(reviews.same_person, "protected_members", return_value={"covered-party"}),
            patch.object(reviews, "_subject", return_value={"active": True, "revision": "revision"}),
            patch.object(reviews, "_proposal_data", return_value={
                "subject_role": "patient", "proposer_office": None, "proposed_action": {"expected_revision": "revision"},
            }),
            patch.object(reviews.audit, "record_event"),
            patch.object(reviews, "_command", return_value={}),
            patch.object(reviews, "create_accountant_notice") as notice,
            patch.object(reviews, "finish_review") as finish,
        ):
            for changed in (replace(PROPOSER, act_role="manager"), replace(PROPOSER, act_office="office")):
                roster.return_value = [changed, ACCOUNTANT]
                actor.role = changed.act_role
                actor.office_id = changed.act_office
                items = reviews.list_coverage_reviews(actor, after=None, request_id="list")["items"]
                self.assertEqual([row["can_decide"] for row in items], [False])
                with self.assertRaisesRegex(reviews.ApiFault, "action_held"):
                    reviews.read_review(review, actor, tokens=Mock(), request_id="read")
                with self.assertRaisesRegex(reviews.ApiFault, "action_held"):
                    reviews.decide_review(review, actor, tokens=Mock(), revision="rev", decision="approve",
                                          request_id="approve", apply_change=apply_change)
                apply_change.assert_not_called()
                notice.assert_not_called()
                finish.assert_not_called()
            roster.return_value = [PROPOSER, ACCOUNTANT]
            actor.role, actor.office_id = PROPOSER.act_role, None
            reviews.decide_review(review, actor, tokens=Mock(), revision="rev", decision="approve",
                                  request_id="retry", apply_change=apply_change)
            apply_change.assert_called_once()
            notice.assert_called_once()
            finish.assert_called_once()

    def test_only_current_reviewer_can_dismiss_stale_coverage_without_applying_it(self):
        review = SimpleNamespace(name="review", practice="practice", office="office", patient="patient",
                                 state="pending", revision="rev", due_at=reviews.review_due(), purpose=None,
                                 proposer_roster="staff", proposer_role="front_desk", subject_party="covered-party",
                                 owner_roster="peer", decider_roster=None)
        review.update = vars(review).update
        patient = {"patient_id": "patient", "party_id": "covered-party", "legal_name": "Synthetic Patient",
                   "active": True, "revision": "new"}
        data = {"subject_role": "patient", "proposer_office": None, "proposed_action": {"expected_revision": "old"}}
        proposer = SimpleNamespace(roster_id="staff")
        reviewer = SimpleNamespace(roster_id="peer")
        apply_change = Mock()

        def decide(actor, decision, revision="rev"):
            return reviews.decide_review(review, actor, tokens=Mock(), revision=revision, decision=decision,
                                         request_id="decision", apply_change=apply_change)

        with (
            patch.object(reviews, "frappe") as db,
            patch.object(reviews, "authority_roster", return_value=[PROPOSER, REVIEWER]) as roster,
            patch.object(reviews.same_person, "protected_members", return_value={"covered-party"}),
            patch.object(reviews, "_subject", return_value=patient),
            patch.object(reviews, "_proposal_data", return_value=data),
            patch.object(reviews, "_masked_proposal", return_value={}),
            patch.object(reviews.audit, "record_event") as audit,
        ):
            for actor in (proposer, reviewer):
                detail = reviews.read_review(review, actor, tokens=Mock(), request_id="detail")
                self.assertTrue(detail["stale_proposal"])
                self.assertFalse(detail["can_decide"])
                self.assertEqual(detail.get("can_reject", False), actor == reviewer)
            audit.reset_mock()
            with self.assertRaisesRegex(reviews.ApiFault, "stale_revision"):
                decide(reviewer, "approve")
            with self.assertRaisesRegex(reviews.ApiFault, "action_held"):
                decide(proposer, "reject")
            with self.assertRaisesRegex(reviews.ApiFault, "stale_revision"):
                decide(reviewer, "reject", "previous-revision")
            roster.return_value = [PROPOSER]
            with self.assertRaisesRegex(reviews.ApiFault, "not_found"):
                decide(reviewer, "reject")
            db.db.set_value.assert_not_called()
            roster.return_value = [PROPOSER, REVIEWER]
            receipt = decide(reviewer, "reject")
            self.assertEqual(receipt["status"], "rejected")
            self.assertEqual(decide(reviewer, "reject"), receipt)
            self.assertEqual(review.decider_roster, reviewer.roster_id)
            db.db.set_value.assert_called_once()
            audit.assert_called_once()
            self.assertEqual(audit.call_args.kwargs["after"]["decision"], "reject")
            apply_change.assert_not_called()

    def test_open_retry_is_bound_to_original_role_and_office(self):
        patient = {"active": True, "patient_id": "pat", "party_id": "party", "office_id": "office",
                   "practice_id": "practice"}
        prior = SimpleNamespace(name="review", revision="rev", state="pending", purpose=None, owner_roster="staff",
                                proposer_role="front_desk", intent_digest="digest", route="one_person",
                                due_at=reviews.review_due())
        api, tokens = Mock(), Mock()
        tokens.fingerprint.return_value = "digest"
        api.db.get_value.return_value = prior
        actor = SimpleNamespace(roster_id="staff", party_id="party", role="front_desk", office_id="office")

        def retry():
            return reviews.open_review(patient, actor, {}, {"fact_kind": "coverage"}, tokens=tokens,
                                       key="same-request", request_id="replay")

        with (
            patch.object(reviews, "frappe", api),
            patch.object(reviews.same_person, "protected_members", return_value={"party"}),
            patch.object(reviews.audit, "own_review_offices", return_value={"review": "office"}),
        ):
            for role, office in (("manager", "office"), ("front_desk", None)):
                actor.role, actor.office_id = role, office
                with self.assertRaisesRegex(reviews.ApiFault, "idempotency_conflict"):
                    retry()
            actor.role, actor.office_id = "front_desk", "office"
            self.assertEqual(retry()["review_id"], "review")
            api.get_doc.assert_not_called()

    def test_patient_proposal_needs_accountant_if_only_staff_member_holds_the_grant(self):
        route = route_own_review(PROPOSER, [PROPOSER, FRONT_DESK])
        self.assertEqual(route.mode, "awaiting_accountant")
        self.assertFalse(reviews._can_decide(route, PROPOSER))
        route = route_own_review(PROPOSER, [PROPOSER, FRONT_DESK, ACCOUNTANT])
        self.assertEqual((route.mode, route.accountant), ("one_person", ACCOUNTANT.roster_id))
        self.assertTrue(reviews._can_decide(route, PROPOSER))
        self.assertFalse(reviews._can_decide(route, ACCOUNTANT))

    def test_another_eligible_human_owns_the_review_even_if_an_accountant_exists(self):
        route = route_own_review(PROPOSER, [PROPOSER, REVIEWER, ACCOUNTANT])
        self.assertEqual((route.mode, route.owner), ("independent", "peer"))

    def test_only_grant_holders_count_but_the_notice_evidence_keeps_everyone(self):
        route = route_own_review(PROPOSER, [PROPOSER, FRONT_DESK, ACCOUNTANT])
        self.assertEqual((route.mode, route.owner, route.accountant), ("one_person", "staff", "accountant"))
        self.assertEqual(route.roster_evidence, [
            {"roster_id": "accountant", "roles": ["outside_accountant"]},
            {"roster_id": "observer", "roles": ["front_desk"]},
        ])

    def test_missing_or_conflicted_accountant_keeps_the_act_held(self):
        conflicted = AuthorityMember("same-human", "covered-party", "human", ("outside_accountant",),
                                     accountant=True)
        route = route_own_review(PROPOSER, [PROPOSER, FRONT_DESK, conflicted])
        self.assertEqual((route.mode, route.owner, route.accountant), ("awaiting_accountant", "staff", None))

    def test_duplicate_human_identity_cannot_supply_independent_approval(self):
        duplicate = AuthorityMember("other-binding", "covered-party", "human", ("manager",), act_role="manager")
        route = route_own_review(PROPOSER, [PROPOSER, duplicate, ACCOUNTANT])
        self.assertEqual(route.mode, "one_person")

    def test_linked_alias_and_their_sponsored_agent_do_not_supply_independence(self):
        alias = AuthorityMember("alias", "linked-party", "human", ("manager",), act_role="manager")
        agent = AuthorityMember("agent", None, "agent", ("agent",), act_role="agent", sponsor="alias")
        route = route_own_review(PROPOSER, [PROPOSER, alias, agent, ACCOUNTANT],
                                 proposer_parties={"linked-party"})
        self.assertEqual((route.mode, route.owner, route.accountant), ("one_person", "staff", "accountant"))
        self.assertIn({"roster_id": "alias", "roles": ["manager"]}, route.roster_evidence)

    def test_legacy_nonhuman_party_never_enters_the_review_roster(self):
        bindings = [
            SimpleNamespace(name=kind, user=kind, party_id="legacy-party", actor_kind=kind,
                            sponsor_roster="staff")
            for kind in ("agent", "integration")
        ]
        db = Mock()
        db.get_values.side_effect = [bindings, [], []]
        with patch.object(reviews, "frappe", SimpleNamespace(db=db)):
            members = reviews.authority_roster("practice", None)
        self.assertEqual([(m.kind, m.party_id, m.sponsor) for m in members],
                         [("agent", None, "staff"), ("integration", None, "staff")])

    def test_agents_block_the_alternative_only_with_an_independent_or_unknown_sponsor(self):
        sponsored = AuthorityMember("agent", None, "agent", ("agent",), act_role="agent", sponsor="staff")
        self.assertEqual(route_own_review(PROPOSER, [PROPOSER, sponsored, ACCOUNTANT]).mode, "one_person")
        for sponsor in ("observer", None):
            other = AuthorityMember("agent", None, "agent", ("agent",), act_role="agent", sponsor=sponsor)
            route = route_own_review(PROPOSER, [PROPOSER, FRONT_DESK, other, ACCOUNTANT])
            self.assertEqual((route.mode, route.owner), ("awaiting_independent_reviewer", "staff"))

    def test_affected_representative_cannot_supply_an_independent_decision(self):
        representative = AuthorityMember("affected", "representative-party", "human",
                                         ("manager",), act_role="manager")
        confirming_own_authority = route_own_review(
            representative, [representative, REVIEWER, ACCOUNTANT], excluded_parties={"unrelated-patient-party"},
        )
        self.assertEqual((confirming_own_authority.mode, confirming_own_authority.owner),
                         ("independent", REVIEWER.roster_id))
        self.assertFalse(reviews._can_decide(confirming_own_authority, representative))
        self.assertTrue(reviews._can_decide(confirming_own_authority, REVIEWER))
        self.assertFalse(reviews._can_decide(confirming_own_authority, ACCOUNTANT))
        route = route_own_review(PROPOSER, [PROPOSER, representative, REVIEWER, ACCOUNTANT],
                                 excluded_parties={"representative-party"})
        self.assertEqual((route.mode, route.owner), ("independent", REVIEWER.roster_id))
        route = route_own_review(PROPOSER, [PROPOSER, ACCOUNTANT], excluded_parties={ACCOUNTANT.party_id})
        self.assertEqual((route.mode, route.accountant), ("awaiting_accountant", None))

    def test_accountant_linked_to_staff_identity_cannot_review(self):
        bindings = [
            SimpleNamespace(name=PROPOSER.roster_id, user="staff-user", party_id=PROPOSER.party_id,
                            actor_kind="human", sponsor_roster=None),
            SimpleNamespace(name=ACCOUNTANT.roster_id, user="accountant-user", party_id=ACCOUNTANT.party_id,
                            actor_kind="human", sponsor_roster=None),
        ]
        grants = [
            SimpleNamespace(roster_binding=PROPOSER.roster_id, role="front_desk", office=None,
                            capability=reviews.CAPABILITY),
            SimpleNamespace(roster_binding=ACCOUNTANT.roster_id, role=reviews.ACCOUNTANT_ROLE, office=None,
                            capability=reviews.ACCOUNTANT_CAPABILITY),
        ]
        data = {"Registry Roster Binding": bindings, "Registry Staff Grant": grants,
                "User": [("staff-user",), ("accountant-user",)]}
        db = Mock()
        db.get_values.side_effect = lambda doctype, *args, **kwargs: data[doctype]
        with patch.object(reviews, "frappe", SimpleNamespace(db=db)), patch.object(
            reviews.same_person, "protected_members", return_value={ACCOUNTANT.party_id, PROPOSER.party_id},
        ):
            roster = {member.roster_id: member for member in reviews.authority_roster("practice", None)}
            self.assertFalse(roster[ACCOUNTANT.roster_id].accountant)
            accountant_actor = SimpleNamespace(role=reviews.ACCOUNTANT_ROLE, practice_id="practice",
                                               roster_id=ACCOUNTANT.roster_id, office_id=None)
            with self.assertRaisesRegex(reviews.ApiFault, "permission_denied"):
                reviews.acknowledge(accountant_actor, "open-notice", request_id="synthetic-alias-refusal")
