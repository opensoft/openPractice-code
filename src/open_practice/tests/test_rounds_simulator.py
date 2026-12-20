from dataclasses import replace
from decimal import Decimal
from unittest import TestCase

from open_practice.rounds_simulator import (
    Block,
    Visit,
    coverage_quote,
    learned_minutes,
    profitability,
    rebalance_pair,
    simulate,
    territory_gap,
)


class RouteTests(TestCase):
    def setUp(self):
        self.block = Block("provider", 180, "home", "office", frozenset("ABC"), buffer=15)
        self.visits = tuple(Visit(f"v{i}", site, 15) for i, site in enumerate("AAABBCC"))
        self.travel = {
            ("home", "A"): 10, ("A", "B"): 10, ("B", "C"): 10, ("C", "office"): 15,
            ("home", "C"): 15, ("C", "B"): 15, ("B", "A"): 15, ("A", "office"): 20,
            ("home", "B"): 20, ("A", "C"): 20, ("C", "A"): 20, ("B", "office"): 20,
        }
        self.overhead = dict.fromkeys("ABC", 5)

    def test_three_required_sites_and_protected_return(self):
        result = simulate(self.block, self.visits, self.travel, self.overhead,
                          required=("A", "B", "C"), baseline=("C", "B", "A"))
        self.assertEqual(len(result.alternatives), 5)
        self.assertFalse(result.missing_travel)
        self.assertEqual(result.reasons, {})
        before, after = result.baseline, result.best
        self.assertEqual(before.drive_minutes, 65)
        self.assertEqual(before.order, ("C", "B", "A"))
        self.assertEqual(len(before.scheduled), 5)
        self.assertEqual(before.pending, ("v5", "v6"))
        self.assertEqual(before.remaining_minutes, 10)
        self.assertEqual(after.drive_minutes, 45)
        self.assertEqual(after.order, ("A", "B", "C"))
        self.assertEqual([len(stop.scheduled) for stop in after.stops], [3, 2, 2])
        self.assertEqual(after.patient_minutes, 105)
        self.assertEqual(after.remaining_minutes, 0)
        self.assertNotIn("home", repr(result))
        self.assertNotIn("office", repr(self.block))
        for plan in (after, *result.alternatives):
            self.assertEqual(plan.overhead_minutes, 15)
            self.assertEqual(plan.buffer_minutes, 15)
            self.assertEqual(plan.drive_minutes + plan.patient_minutes + plan.overhead_minutes
                             + plan.remaining_minutes + plan.buffer_minutes, self.block.minutes)
            self.assertCountEqual(plan.scheduled + plan.pending, [v.id for v in self.visits])

    def test_northern_stops_different_origins_and_returns(self):
        travel = {("home", "A"): 10, ("A", "B"): 10, ("B", "office"): 30,
                  ("office", "B"): 40, ("B", "A"): 10, ("A", "home"): 20}
        visits = (Visit("a", "A", 60), Visit("b", "B", 45))
        morning = simulate(self.block, visits, travel, self.overhead, required=("B", "A"))
        self.assertEqual(morning.best.patient_minutes, 105)
        self.assertEqual(morning.best.remaining_minutes, 0)
        afternoon = simulate(replace(self.block, start="office", end="home"),
                             visits, travel, self.overhead, required=("A", "B"))
        self.assertEqual(afternoon.best.drive_minutes, 70)
        self.assertEqual(afternoon.best.pending, ("b",))
        self.assertEqual(afternoon.best.order, ("B", "A"))

    def test_ineligible_unknown_and_overflow_remain_pending(self):
        visits = [Visit("later", "B", None), Visit("other", "X", 5),
                  Visit("too-long", "A", 145), Visit("fits", "A", 90)]
        result = simulate(self.block, visits, self.travel, self.overhead)
        self.assertEqual(result.best.order, ("A",))
        self.assertEqual(result.best.scheduled, ("fits",))
        self.assertEqual(result.best.pending, ("later", "other", "too-long"))
        self.assertIn("ineligible", result.reasons["other"])
        self.assertIn("review", result.reasons["later"])
        self.assertIn("capacity", result.reasons["too-long"])
        self.assertEqual(result.best.remaining_minutes, 40)

    def test_original_stop_with_unknown_duration_keeps_its_travel_and_setup(self):
        visits = [Visit("a", "A", 20), Visit("b", "B", None)]
        travel = {("home", "A"): 5, ("A", "office"): 5, ("A", "B"): 5, ("B", "office"): 5}
        result = simulate(self.block, visits, travel, self.overhead, baseline=("A", "B"))
        self.assertFalse(result.missing_travel)
        self.assertEqual(result.baseline.order, ("A", "B"))
        self.assertEqual(result.baseline.drive_minutes, 15)
        self.assertEqual(result.baseline.overhead_minutes, 10)
        self.assertEqual(result.baseline.pending, ("b",))
        self.assertEqual(result.best.order, ("A",))
        self.assertEqual(result.best.drive_minutes, 10)
        self.assertEqual(result.best.pending, ("b",))
        self.assertIn("review", result.reasons["b"])

    def test_unknown_duration_does_not_bypass_baseline_constraints(self):
        visits = [Visit("a", "A", 20), Visit("b", "B", None)]
        for change in (
            dict(block=replace(self.block, eligible_sites=frozenset({"A"}))),
            dict(block=replace(self.block, minutes=60)),
            dict(required=("C",)),
            dict(travel={("home", "A"): 5, ("A", "office"): 5}),
            dict(overhead={"A": 5}),
        ):
            args = dict(block=self.block, visits=visits, travel=self.travel,
                        overhead=self.overhead, baseline=("A", "B"))
            with self.subTest(change=change):
                self.assertIsNone(simulate(**{**args, **change}).baseline)

    def test_do_not_drop_a_required_site_when_an_optional_stop_would_fit(self):
        visits = [Visit("only", "A", 130)]
        self.assertEqual(simulate(self.block, visits, self.travel, self.overhead).best.pending, ())
        result = simulate(self.block, visits, self.travel, self.overhead, required=("C",))
        self.assertEqual(result.best.order, ("C",))
        self.assertEqual(result.best.scheduled, ())
        self.assertEqual(result.best.pending, ("only",))
        self.assertIsNone(simulate(replace(self.block, minutes=20), visits,
                                   self.travel, self.overhead, required=("C",)).best)

    def test_directional_allowance_must_include_return(self):
        visits = self.visits[:1]
        result = simulate(self.block, visits, {("home", "A"): 10, ("office", "A"): 5},
                          self.overhead, baseline=("A",))
        self.assertTrue(result.missing_travel)
        self.assertIsNone(result.best)
        self.assertIsNone(result.baseline)
        self.assertIn("travel", result.reasons["v0"])
        # A zero-duration leg is valid when the provider is already at the site.
        colocated = replace(self.block, start="A", end="A")
        self.assertEqual(simulate(colocated, visits, {}, self.overhead).best.drive_minutes, 0)

    def test_transitions_charged_only_between_consecutive_visits_at_one_stop(self):
        block = replace(self.block, transition=3)
        six = tuple(Visit(str(i), "A", 15) for i in range(6))
        plan = simulate(block, six, self.travel, self.overhead).best
        self.assertEqual(plan.overhead_minutes, 5 + 5 * 3)
        self.assertEqual(plan.remaining_minutes, 25)
        shorter = simulate(replace(block, minutes=154), six, self.travel, self.overhead).best
        self.assertEqual(shorter.pending, ("5",))
        self.assertEqual(shorter.overhead_minutes, 5 + 4 * 3)

    def test_priority_precedes_route_order_cost_and_revenue(self):
        visits = [Visit("requested-first", "C", 120), Visit("short", "A", 15)]
        result = simulate(self.block, visits, self.travel, self.overhead)
        self.assertEqual(result.best.scheduled, ("requested-first",))
        self.assertEqual(result.best.pending, ("short",))
        # Reordering the input tables does not reorder the practice's priority list.
        again = simulate(self.block, visits, dict(reversed(list(self.travel.items()))), self.overhead)
        self.assertEqual(result, again)

    def test_reject_invalid_capacity_estimates_and_duplicate_demands(self):
        for value in (-1, 1.5, False):
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    Visit("v", "A", value)
                with self.assertRaises(ValueError):
                    simulate(self.block, self.visits, {**self.travel, ("A", "B"): value}, self.overhead)
        with self.assertRaises(ValueError):
            simulate(self.block, self.visits * 2, self.travel, self.overhead)
        with self.assertRaises(ValueError):
            simulate(self.block, self.visits, self.travel, {})
        with self.assertRaises(ValueError):
            simulate(self.block, self.visits, self.travel, self.overhead, required=("X",))
        with self.assertRaises(ValueError):
            simulate(self.block, self.visits, self.travel, self.overhead, baseline=("A", "A"))
        with self.assertRaises(ValueError):
            replace(self.block, buffer=181)
        with self.assertRaises(ValueError):
            Visit("v", "A", 0)
        four_sites = replace(self.block, eligible_sites=frozenset("ABCD"))
        extra_visits = (*self.visits, Visit("extra", "D", 30))
        with self.assertRaisesRegex(ValueError, "at most three"):
            simulate(four_sites, extra_visits, self.travel, self.overhead)


class RebalanceTests(TestCase):
    def setUp(self):
        sites = ("E1", "E2", "W1", "W2")
        self.block = Block("provider", 180, "office", "office", frozenset(sites), buffer=15)
        self.visits = [Visit("visit-" + site, site, 30) for site in sites]
        points = (*sites, "office")
        self.travel = {
            (a, b): 15 if "office" in (a, b) else 5 if a[0] == b[0] else 35
            for a in points for b in points if a != b
        }
        self.overhead = dict.fromkeys(sites, 5)
        self.current = (("E1", "W1"), ("E2", "W2"))

    def compare(self, **overrides):
        args = dict(first=self.block, second=self.block, visits=self.visits, travel=self.travel,
                    overhead=self.overhead, baseline=self.current)
        return rebalance_pair(**{**args, **overrides})

    def test_group_nearby_sites_with_one_booking_per_request(self):
        result = self.compare()
        self.assertEqual([p.drive_minutes for p in result.baseline], [65, 65])
        self.assertEqual([p.order for p in result.proposal], [("E1", "E2"), ("W1", "W2")])
        self.assertEqual([p.drive_minutes for p in result.proposal], [35, 35])
        self.assertEqual(result.saved_minutes, 60)
        self.assertCountEqual(result.moved_sites, ["E2", "W1"])
        self.assertCountEqual([ref for p in result.proposal for ref in p.scheduled],
                              [v.id for v in self.visits])
        self.assertEqual(self.current, (("E1", "W1"), ("E2", "W2")))

    def test_protected_or_ineligible_sites_cannot_switch_blocks(self):
        pinned = self.compare(protected=("W1",))
        self.assertEqual(pinned.proposal[0].order, ("W1", "W2"))
        self.assertEqual(pinned.saved_minutes, 60)
        for result in (self.compare(protected=self.current[0]),
                       self.compare(first=replace(self.block, eligible_sites=frozenset(self.current[0])),
                                    second=replace(self.block, eligible_sites=frozenset(self.current[1])))):
            self.assertEqual(result.proposal, result.baseline)
            self.assertEqual(result.moved_sites, ())
            self.assertEqual(result.saved_minutes, 0)

    def test_earlier_pending_request_cannot_block_a_safe_regrouping(self):
        visits = [Visit("E1", "E1", 60), Visit("pending", "E1", 60),
                  Visit("W1", "W1", 30), Visit("E2", "E2", 30), Visit("W2", "W2", 60)]
        result = self.compare(visits=visits, protected=("E1", "W2"))
        self.assertEqual([p.order for p in result.proposal], [("E1", "E2"), ("W1", "W2")])
        self.assertEqual(result.saved_minutes, 60)
        for pair in (result.baseline, result.proposal):
            self.assertEqual([ref for p in pair for ref in p.pending], ["pending"])
            self.assertCountEqual([ref for p in pair for ref in p.scheduled], ["E1", "W1", "E2", "W2"])

    def test_no_travel_saving_can_displace_an_existing_visit(self):
        # A pair of 65-minute visits exceeds a geographically grouped day's capacity.
        visits = [replace(v, minutes=65 if v.site.startswith("E") else 20) for v in self.visits]
        result = self.compare(visits=visits)
        self.assertEqual(result.proposal, result.baseline)
        self.assertEqual([p.pending for p in result.baseline], [(), ()])

    def test_missing_travel_and_ambiguous_assignments_need_review(self):
        with self.assertRaises(ValueError):
            self.compare(travel={})
        duplicate_visits = self.visits + [Visit("visit-E1", "W2", 15)]
        with self.assertRaisesRegex(ValueError, "unique reference"):
            self.compare(visits=duplicate_visits)
        with self.assertRaises(ValueError):
            self.compare(protected=("wrong",))
        with self.assertRaises(ValueError):
            self.compare(baseline=(("E1",), ("E1", "W2")))


class EstimateTests(TestCase):
    def test_reviewed_observations_sparse_fallback_and_policy_floor(self):
        self.assertEqual(learned_minutes([], 20), 20)
        self.assertEqual(learned_minutes([16, 20], 25), 25)
        self.assertEqual(learned_minutes([21, 23, 24], 25), 23)
        self.assertEqual(learned_minutes([21, 23, 24], 25, minimum=30), 30)
        self.assertEqual(learned_minutes([0, 0, 0], 5), 0)
        with self.assertRaises(ValueError):
            learned_minutes([-1], 25)
        with self.assertRaises(ValueError):
            learned_minutes([], 25, min_samples=0)

    def test_territory_shortage_survives_spare_capacity_elsewhere(self):
        self.assertEqual(territory_gap(32 * 60, 24 * 60), 8 * 60)
        self.assertEqual(territory_gap(32 * 60, 24 * 60 + (2 * 5 - 2) * 60), 0)
        self.assertEqual(territory_gap(21 * 60, 25 * 60), 0)
        with self.assertRaises(ValueError):
            territory_gap(1, -1)

    def test_net_collections_distinct_from_provider_time_and_overhead(self):
        p = profitability(12, 110, 290, 120, 140, 180)
        self.assertEqual(p.revenue, 1320)
        self.assertEqual(p.contribution, 600)
        self.assertEqual(p.cost, 900)
        self.assertEqual(p.profit, 420)
        self.assertEqual(p.margin_percent, Decimal("31.82"))

    def test_zero_visit_pricing_guarantees_the_requested_margin_on_reserved_costs(self):
        p = profitability(0, 110, 120 + 40 + 20, 120, 15, 30)
        self.assertIsNone(p.margin_percent)
        self.assertEqual(p.profit, -405)
        quote = coverage_quote(p.cost, 25, 52)
        self.assertEqual(quote.per_round, 540)
        self.assertEqual(quote.monthly, 2340)
        self.assertEqual(quote.round_fees, 28080)
        self.assertEqual(quote.retainer_fees - p.cost * 52, 7020)
        self.assertEqual(coverage_quote(p.cost, 25, 53).monthly, 2385)
        self.assertEqual(coverage_quote(455, 25, 52).per_round, Decimal("606.67"))

    def test_quote_uses_exact_labor_cost_before_rounding_either_option(self):
        # Cost per round is 590/3. Rounding even at 28 significant digits
        # before converting to a retainer can push the price up one cent.
        economics = profitability(0, 110, 65, 140, 15, 30)
        self.assertEqual(f"{economics.cost:,.2f}", "196.67")
        quote = coverage_quote(economics, 20, 36)
        self.assertEqual(quote.per_round, Decimal("245.84"))
        self.assertEqual(quote.monthly, Decimal("737.50"))
        self.assertEqual(quote.round_fees, Decimal("8850.24"))
        self.assertEqual(quote.retainer_fees, Decimal("8850.00"))

    def test_exact_scalar_cost_just_above_a_cent_boundary_still_rounds_up(self):
        quote = coverage_quote(Decimal("196.6666666666666666666666666667"), 20, 36)
        self.assertEqual(quote.monthly, Decimal("737.51"))

    def test_fractional_margin_just_below_one_hundred_percent(self):
        quote = coverage_quote(1, Decimal("99.99"), 12)
        self.assertEqual(quote.per_round, Decimal("10000.00"))
        self.assertEqual(quote.monthly, Decimal("10000.00"))

    def test_independent_rounding_and_invalid_commercial_assumptions(self):
        quote = coverage_quote(1, 25, 52)
        self.assertEqual(quote.per_round, Decimal("1.34"))
        self.assertEqual(quote.monthly, Decimal("5.78"))
        self.assertEqual(quote.retainer_fees, Decimal("69.36"))
        self.assertEqual(quote.round_fees, Decimal("69.68"))
        self.assertEqual(coverage_quote(405, 0, 52).per_round, 405)
        for args in ((-1, 0, 52), (405, 100, 52), (405, -2, 52), (405, 1, 0),
                     (405, 25, 52, 0), (405, 0.1, 52), (Decimal("NaN"), 25, 52),
                     (Decimal("Infinity"), 25, 52), (405, None, 52)):
            with self.subTest(args=args), self.assertRaises(ValueError):
                coverage_quote(*args)
