"""Synthetic scope of work created by ending one active edge."""

from unittest import TestCase

from open_practice.registry.same_person import separated_pairs


class SplitPairTests(TestCase):
    def test_alternate_path_creates_no_crossing_pairs(self):
        self.assertEqual(separated_pairs({"a", "b", "c"}, {"a", "b", "c"}), [])

    def test_a_split_records_each_crossing_pair_once_in_canonical_order(self):
        self.assertEqual(
            separated_pairs({"a", "d"}, {"b", "c"}),
            [("a", "b"), ("a", "c"), ("b", "d"), ("c", "d")],
        )
