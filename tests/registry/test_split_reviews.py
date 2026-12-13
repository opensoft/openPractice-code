"""Synthetic scope of work created by ending one active edge."""

from importlib import import_module
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

import open_practice
import open_practice.registry as registry
from open_practice.registry.same_person import separated_pairs
from open_practice.registry.transport import ApiFault


with patch.dict(vars(open_practice)), patch.dict(vars(registry)), patch.dict(
    "sys.modules", {"frappe": Mock(), "frappe.utils": Mock()},
):
    charges = import_module("open_practice.registry.charge_reconciliation")
    split = import_module("open_practice.registry.split_reviews")
    retirement = import_module("open_practice.registry.duplicate_retirement")


class SplitPairTests(TestCase):
    def test_dependency_work_requires_complete_projections_for_both_active_roles(self):
        roles = [SimpleNamespace(name="b", active=1), SimpleNamespace(name="a", active=1)]
        with patch.object(charges.frappe.db, "get_values") as query, patch.object(
            charges, "charge_history"
        ) as history, patch.object(charges.reviews, "work_now"):
            query.return_value = [("first", "same_date"), ("second", "dependency_unavailable")]
            history.side_effect = [(), None]
            self.assertEqual(charges.pair_work("scope", roles), (["first", "second"], "unavailable"))
            self.assertEqual(query.call_args.args[1], {
                "practice": "scope", "patient_a": "a", "patient_b": "b", "state": "held",
                "kind": ["in", ["same_date", "dependency_unavailable"]],
            })
            self.assertTrue(query.call_args.kwargs["for_update"])
            history.side_effect = [(), ()]
            self.assertEqual(charges.pair_work("scope", roles), (["first", "second"], "ready"))
            roles[0].active = 0
            self.assertEqual(charges.pair_work("scope", roles), (["first", "second"], "inactive"))
            query.return_value = [("first", "same_date")]
            self.assertEqual(charges.pair_work("scope", roles), (["first"], None))
            self.assertEqual(charges.pair_work("scope", roles[:1]), ([], None))

    def test_dependency_disposition_requires_every_item_and_ready_history(self):
        affected = {"contact_reviews": [], "role_holds": [], "charge_work": ["first", "second"]}
        supplied = {"contact_work": [], "role_work": [], "charge_work": ["first"],
                    "contact_policy": "keep_for_recheck", "role_policy": "recheck_registration",
                    "charge_policy": "return_for_finalization", "restriction_policy": "apply_remaining"}
        request = {"decision": "release", "dispositions": supplied}
        with self.assertRaises(ApiFault) as missing:
            split._disposition(request, affected)
        self.assertEqual(missing.exception.code, "incomplete_disposition")
        supplied["charge_work"].append("second")
        for state in ("inactive", "unavailable", "unrecognized"):
            affected["charge_history_status"] = state
            with self.assertRaises(ApiFault) as refusal:
                split._disposition(request, affected)
            self.assertEqual(refusal.exception.code, "action_held")
            supplied["charge_policy"] = "retain"
            self.assertEqual(split._disposition(request, affected), supplied)
            supplied["charge_policy"] = "return_for_finalization"
        affected["charge_history_status"] = "ready"
        self.assertEqual(split._disposition(request, affected), supplied)

    def test_only_approved_retirements_crossing_the_split_are_selected_in_either_direction(self):
        forward = SimpleNamespace(party_a="a", party_b="c")
        reverse = SimpleNamespace(party_a="d", party_b="b")
        rows = [forward, SimpleNamespace(party_a="a", party_b="b"), reverse,
                SimpleNamespace(party_a="c", party_b="d")]
        with patch.object(retirement.frappe.db, "get_values", return_value=rows) as query:
            actual = retirement.crossing_retirements("office-practice", {"a", "b"}, {"c", "d"})
        self.assertEqual(actual, [forward, reverse])
        self.assertEqual(query.call_args.args[1], {
            "practice": "office-practice", "state": "approved", "kind": "duplicate_retirement",
            "party_a": ["in", ["a", "b", "c", "d"]], "party_b": ["in", ["a", "b", "c", "d"]],
        })
        self.assertTrue(query.call_args.kwargs["for_update"])

    def test_retirement_compares_signed_role_ownership_and_requires_relationship_evidence(self):
        review = SimpleNamespace(name="prior", practice="scope", party_a="a", party_b="b", decision_event="signed")
        roles = [SimpleNamespace(name="old", party="a"), SimpleNamespace(name="staying", party="b")]
        action = {"duplicate_patient_id": "old", "staying_patient_id": "staying", "effective_on": "2025-05-06"}
        saved = {"action": action, "relationship_work": "work"}
        receipt = dict(action, relationship_work_id="work", status="approved", reason_code="duplicate", review_id="prior")
        with patch.object(retirement, "_read_proposal", return_value=saved), patch.object(
            retirement.audit, "read_event_after", return_value={"receipt": receipt},
        ) as audit_read, patch.object(retirement, "_work_state", return_value="open") as state:
            for status in ("open", "resolved"):
                state.return_value = status
                audit_read.reset_mock()
                self.assertEqual(retirement.split_retirement(review, roles, None), {
                    "review_id": "prior", "retired_party_id": "a", "effective_on": "2025-05-06",
                    "relationship_state": status,
                })
                audit_read.assert_called_once_with("scope", "signed", action="retire_duplicate",
                                                   subjects=["prior", "old", "staying", "work"])
            for which in ("work_missing", "work_unknown", "changed_receipt", "different_patient"):
                state.return_value = {"work_missing": None, "work_unknown": "unknown"}.get(which, "resolved")
                receipt["relationship_work_id"] = "other" if which == "changed_receipt" else "work"
                with self.assertRaises(ApiFault) as refusal:
                    retirement.split_retirement(review, roles[1:] if which == "different_patient" else roles, None)
                self.assertEqual(refusal.exception.code, "action_held")

    def test_retirement_requires_an_explicit_decision_for_each_signed_review(self):
        affected = {"contact_reviews": [], "role_holds": [], "charge_work": [],
                    "retirement_work": [{"review_id": "first"}, {"review_id": "second"}]}
        first = {"review_id": "first", "decision": "preserve_and_recheck"}
        second = {**first, "review_id": "second"}
        for decision, policy in (("retain", "retain"), ("release", "apply_remaining")):
            supplied = {"contact_work": [], "role_work": [], "contact_policy": "keep_for_recheck",
                        "role_policy": "recheck_registration", "charge_policy": "retain",
                        "restriction_policy": policy}
            payload = {"decision": decision, "dispositions": supplied}
            for entries in (None, [], [first], [first, first], [first, dict(second, review_id="other")]):
                if entries is not None:
                    supplied["retirement_work"] = entries
                with self.assertRaises(ApiFault) as refusal:
                    split._disposition(payload, affected)
                self.assertEqual(refusal.exception.code, "incomplete_disposition")
            for invalid in ("first", [first, "second"], [first, dict(second, decision="reactivate")],
                            [first, dict(second, notes="unexpected")]):
                supplied["retirement_work"] = invalid
                with self.assertRaises(ApiFault) as refusal:
                    split._disposition(payload, affected)
                self.assertEqual(refusal.exception.code, "invalid_request")
            supplied["retirement_work"] = [second, first]
            self.assertEqual(split._disposition(payload, affected), supplied)

    def test_split_decision_requires_current_retirement_work_and_preserves_patient_roles(self):
        actor = SimpleNamespace(practice_id="practice", roster_id="independent")
        case = SimpleNamespace(name="case", practice="practice", revision="revision", state="pending")
        pair = SimpleNamespace(name="pair", party_a="a", party_b="b", state="open", charge_state="held")
        people = [SimpleNamespace(name=p, legal_name_json='{"single":"Synthetic"}', birth_date=None, modified=1)
                  for p in ("a", "b")]
        roles = [SimpleNamespace(name="staying", party="a", active=1), SimpleNamespace(name="old", party="b", active=0)]
        request = {"practice_id": case.practice, "kind": split.KIND, "review_id": case.name, "pair_id": pair.name}
        tokens = Mock()
        tokens.fingerprint.side_effect = lambda purpose, data: repr((purpose, data))
        tokens.seal.side_effect = lambda kind, scope, data: data
        tokens.open.side_effect = lambda data, kind, scope: data
        work = {"review_id": "prior", "retired_party_id": "b", "effective_on": "2025-05-06",
                "relationship_state": "open"}
        with (
            patch.object(split, "authorize_request", return_value=actor),
            patch.object(split, "_load", return_value=(case, set())),
            patch.object(split, "_pair_rows", return_value=[pair]),
            patch.object(split, "_pair_parties", return_value=({"a", "b"}, roles)),
            patch.object(split, "_affected_registry_work", return_value={
                "contact_reviews": [], "role_holds": [], "restriction_codes": {}, "instruction_versions": [],
                "work_offices": [],
            }),
            patch.object(split, "_authorize_offices"),
            patch.object(split, "same_person", PAIR_PROTECTION="Registry Pair Protection"),
            patch.object(split, "audit") as audit,
            patch.object(split.frappe, "db") as db,
            patch.object(charges, "pair_work", return_value=([], None)),
            patch.object(registry, "duplicate_retirement", retirement, create=True),
            patch.object(retirement, "crossing_retirements", return_value=["prior"]),
            patch.object(retirement, "split_retirement", side_effect=lambda *_: dict(work)),
        ):
            db.get_values.return_value = people
            db.exists.return_value = False
            view = split.read_review(request, case.practice, "read", tokens=tokens)
            self.assertEqual(view["affected_work"]["retirement_work"], [work])
            choices = {"contact_work": [], "role_work": [], "restriction_policy": "retain",
                       "contact_policy": "keep_for_recheck", "role_policy": "recheck_registration",
                       "charge_policy": "retain"}
            command = dict(request, decision="retain", reason_code="retain_protection", dispositions=choices,
                           comparison=view["comparison"], review_revision=view["review_revision"])
            with self.assertRaises(ApiFault) as missing:
                split.decide_review(command, case.practice, "omit", tokens=tokens)
            self.assertEqual(missing.exception.code, "incomplete_disposition")
            choices["retirement_work"] = [{"review_id": "prior", "decision": "preserve_and_recheck"}]
            work["relationship_state"] = "resolved"
            with self.assertRaises(ApiFault) as stale:
                split.decide_review(command, case.practice, "stale", tokens=tokens)
            self.assertEqual(stale.exception.code, "stale_revision")
            db.set_value.assert_not_called()
            current = split.read_review(request, case.practice, "refresh", tokens=tokens)
            command["comparison"] = current["comparison"]
            receipt = split.decide_review(command, case.practice, "sign", tokens=tokens)
            self.assertEqual(receipt["pair_state"], "retained")
            after = audit.record_event.call_args.kwargs["after"]
            self.assertEqual(after["retirement_work"], [work])
            self.assertEqual(after["dispositions"], choices)
            self.assertEqual([call.args[:2] for call in db.set_value.call_args_list],
                             [("Registry Pair Protection", "pair"), (split.REVIEW, "case")])

    def test_alternate_path_creates_no_crossing_pairs(self):
        self.assertEqual(separated_pairs({"a", "b", "c"}, {"a", "b", "c"}), [])

    def test_a_split_records_each_crossing_pair_once_in_canonical_order(self):
        self.assertEqual(
            separated_pairs({"a", "d"}, {"b", "c"}),
            [("a", "b"), ("a", "c"), ("b", "d"), ("c", "d")],
        )
