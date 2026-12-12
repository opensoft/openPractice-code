"""Registry own-record review rules with synthetic roster evidence."""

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
                                   scope={"patient": "staff-party"}, proposer_role="practice_manager")
            self.assertEqual(route.mode, "awaiting_accountant")
            with self.assertRaisesRegex(reviews.ApiFault, "action_held"):
                reviews._route("practice", "office", "staff", "staff-party",
                               scope={"patient": "staff-party"}, proposer_role="office_staff")

    def test_guarantor_proposal_cannot_move_to_another_recorded_role(self):
        review = SimpleNamespace(practice="practice", proposal_event="event", name="review", patient="patient",
                                 subject_party="party", purpose=reviews.GUARANTOR_PURPOSE, intent_digest="digest",
                                 proposer_roster="staff", proposer_role="other-role")
        data = {"proposed_action": {}, "guarantor_scope": {}, "proposer_roster": "staff", "proposer_role": "verified-role"}
        tokens = Mock()
        tokens.fingerprint.return_value = "digest"
        with patch.object(reviews.audit, "read_event_after", return_value=data):
            with self.assertRaisesRegex(reviews.audit.AuditUnavailable, "authority failed verification"):
                reviews._proposal_data(review, tokens)
            review.proposer_role = "verified-role"
            self.assertEqual(reviews._proposal_data(review, tokens), data)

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
