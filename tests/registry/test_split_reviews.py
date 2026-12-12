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

    def test_alternate_path_creates_no_crossing_pairs(self):
        self.assertEqual(separated_pairs({"a", "b", "c"}, {"a", "b", "c"}), [])

    def test_a_split_records_each_crossing_pair_once_in_canonical_order(self):
        self.assertEqual(
            separated_pairs({"a", "d"}, {"b", "c"}),
            [("a", "b"), ("a", "c"), ("b", "d"), ("c", "d")],
        )
