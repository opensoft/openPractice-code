from dataclasses import replace
from unittest import TestCase

from open_practice.parallel_rounds import Clinician, Need, preview


class ParallelRoundsTests(TestCase):
    def setUp(self):
        self.roster = (
            Clinician("A", 0, 180, 30, 30),
            Clinician("B", 0, 120, 30, 30),
            Clinician("C", 0, 180, 30, 30, confirmed=False),
            Clinician("D", 0, 180, 30, 30, eligible=False),
        )
        self.needs = tuple(Need(str(i), 15 if i < 6 else 30) for i in range(9))

    def test_two_clinicians_cover_nine_residents(self):
        result = preview(self.roster, self.needs)
        self.assertEqual((result.rostered, result.eligible, result.available, result.headcount), (4, 3, 2, 2))
        self.assertEqual(result.capacity, {"A": 120, "B": 60})
        self.assertEqual(result.pending, {})
        self.assertEqual([a.id for a in result.assignments], [v.id for v in self.needs])
        self.assertEqual([a.provider for a in result.assignments], ["A"] * 7 + ["B"] * 2)
        self.assertEqual([(a.start, a.end) for a in result.assignments],
                         [(i, i + 15) for i in range(30, 120, 15)] + [(120, 150), (30, 60), (60, 90)])

    def test_two_needs_for_one_resident_cannot_overlap_across_clinicians(self):
        clinicians = (Clinician("A", 0, 30), Clinician("B", 0, 30))
        visits = (Need("check", 30, resident="resident", providers=("A",)),
                  Need("review", 30, resident="resident", providers=("B",)))
        result = preview(clinicians, visits)
        self.assertEqual([slot.id for slot in result.assignments], ["check"])
        self.assertIn("review", result.pending)
        result = preview((clinicians[0], Clinician("B", 0, 60)), visits)
        self.assertEqual([(slot.start, slot.end) for slot in result.assignments], [(0, 30), (30, 60)])

    def test_cap_limits_distinct_providers_without_hiding_availability(self):
        one = preview(self.roster, self.needs, cap=1)
        self.assertEqual((one.available, one.headcount), (2, 1))
        self.assertEqual(one.pending, {"7": "Provider cap reached", "8": "Provider cap reached"})
        none = preview(self.roster, self.needs, cap=0)
        self.assertEqual(none.assignments, ())
        self.assertEqual(len(none.pending), 9)

    def test_callout_does_not_substitute_pending_or_ineligible_coverage(self):
        before = preview(self.roster, self.needs)
        absent = (replace(self.roster[0], confirmed=False), *self.roster[1:])
        after = preview(absent, self.needs)
        self.assertEqual(after.capacity, {"B": 60})
        self.assertEqual([a.id for a in after.assignments], ["0", "1", "2", "3"])
        self.assertEqual(len(after.pending), 5)
        self.assertEqual(before, preview(self.roster, self.needs))

    def test_compare_provider_choices_to_preserve_restricted_visits(self):
        needs = (Need("either", 60), Need("only-a", 120, providers=("A",)))
        result = preview(self.roster, needs)
        self.assertEqual([a.provider for a in result.assignments], ["B", "A"])
        self.assertEqual(result.pending, {})

    def test_unknown_duration_and_ineligible_residents_remain_pending(self):
        needs = (Need("unknown", None), Need("blocked", 30, providers=()),
                 Need("pending", 30, providers=("C",)), Need("ok", 30))
        result = preview(self.roster, needs)
        self.assertEqual(result.pending, {"unknown": "Duration needs review",
                                          "blocked": "No eligible provider for this visit",
                                          "pending": "No confirmed provider for this visit"})
        self.assertEqual(result.assignments[0].id, "ok")

    def test_single_assistant_cannot_cover_overlapping_procedures(self):
        assisted = tuple(replace(n, resources=("assistant",)) for n in self.needs)
        result = preview(self.roster, assisted, resources={"assistant": ((30, 150),)})
        self.assertEqual(len(result.assignments), 7)
        self.assertEqual(set(result.pending), {"7", "8"})
        self.assertIn("simultaneous", result.pending["7"])
        self.assertTrue(all(a.resources == ("assistant",) for a in result.assignments))
        intervals = sorted((a.start, a.end) for a in result.assignments)
        self.assertTrue(all(a[1] <= b[0] for a, b in zip(intervals, intervals[1:])))

    def test_require_all_resources_for_full_duration_and_allow_adjacent_slots(self):
        needs = (Need("a", 30, providers=("A",), resources=("room", "assistant")),
                 Need("b", 30, providers=("B",), resources=("assistant",)))
        absent = preview(self.roster, needs)
        self.assertIn("confirmed window", absent.pending["a"])
        resources = {"room": ((60, 90),), "assistant": ((55, 90), (30, 55))}
        result = preview(self.roster, needs, resources=resources)
        self.assertEqual([(a.start, a.end) for a in result.assignments], [(60, 90), (30, 60)])
        resources["assistant"] = ((30, 65), (70, 90))
        result = preview(self.roster, needs, resources=resources)
        self.assertEqual([a.id for a in result.assignments], ["b"])
        self.assertIn("a", result.pending)

    def test_transition_applies_before_and_after_insertion_without_truncation(self):
        provider = replace(self.roster[0], transition=5)
        needs = (Need("middle", 30, resources=("room",)), Need("first", 30),
                 Need("last", 50), Need("overflow", 1))
        result = preview([provider], needs, resources={"room": ((65, 95),)})
        self.assertEqual([(a.start, a.end) for a in result.assignments], [(65, 95), (30, 60), (100, 150)])
        self.assertEqual(result.pending, {"overflow": "No contiguous provider time found"})

    def test_zero_usable_minutes_and_empty_demand(self):
        provider = Clinician("E", 0, 30, before=20, after=20)
        self.assertEqual(preview([provider], self.needs).capacity, {"E": 0})
        self.assertEqual(preview([], []).headcount, 0)

    def test_invalid_or_duplicate_inputs_fail_before_planning(self):
        for cap in (-1, False, 1.5):
            with self.subTest(cap=cap), self.assertRaises(ValueError):
                preview(self.roster, self.needs, cap=cap)
        with self.assertRaises(ValueError):
            preview(self.roster * 2, self.needs)
        with self.assertRaises(ValueError):
            preview(self.roster, self.needs * 2)
        with self.assertRaises(ValueError):
            preview(self.roster, self.needs, resources={"A": ((0, 60),)})
        with self.assertRaises(ValueError):
            preview(self.roster, self.needs, resources={"room": ((60, 60),)})
        with self.assertRaises(ValueError):
            Clinician("A", 0, 60, confirmed=1)
        with self.assertRaises(ValueError):
            Clinician(" A", 0, 60)
        with self.assertRaises(ValueError):
            Clinician("A", 0, 1441)
        with self.assertRaises(ValueError):
            Need("n", 0)
        with self.assertRaises(ValueError):
            Need("n", 10, providers="AB")
