"""Synthetic coverage for traversal of active same-person links."""

from unittest import TestCase

from open_practice.registry.same_person import active_component


class SamePersonGraphTest(TestCase):
    def setUp(self):
        self.active_edges = {
            ("staff", "patient"), ("patient", "guarantor"), ("guarantor", "staff"),
            ("guarantor", "contact"), ("unrelated_a", "unrelated_b"),
        }

    def component(self, party):
        return active_component(party, self.neighbors)

    def neighbors(self, frontier):
        for left, right in self.active_edges:
            if left in frontier:
                yield right
            if right in frontier:
                yield left

    def test_transitive_component_excludes_unrelated_parties(self):
        expected = {"staff", "patient", "guarantor", "contact"}
        for party in expected:
            self.assertEqual(self.component(party), expected)
        self.assertEqual(self.component("unrelated_b"), {"unrelated_a", "unrelated_b"})
        self.assertEqual(self.component("unlinked"), {"unlinked"})

    def test_alternate_path_survives_ending_one_edge(self):
        self.active_edges.remove(("staff", "patient"))
        self.assertEqual(self.component("staff"), {"staff", "patient", "guarantor", "contact"})

        self.active_edges.remove(("guarantor", "staff"))
        self.assertEqual(self.component("staff"), {"staff"})
        self.assertEqual(self.component("patient"), {"patient", "guarantor", "contact"})
