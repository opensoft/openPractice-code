from dataclasses import replace
from decimal import Decimal
from unittest import TestCase

from open_practice.territories import Prospect, Shift, Window, compare_prospects, coverage


class TerritoryCoverageTests(TestCase):
    def setUp(self):
        days = ("Monday", "Wednesday")
        self.north = tuple(Window("North", day, "rounds", 960, 720, gap_start=540) for day in days)
        self.other = tuple(Window(area, "Monday", "rounds", 240, 480)
                           for area in ("South", "East", "West"))
        self.shifts = tuple(Shift("North", day, "rounds", 510, 810, 30, 30) for day in days)

    def test_local_shortage_survives_positive_net_capacity(self):
        before = coverage(self.north + self.other)
        self.assertEqual(before.net_spare, 240)
        self.assertEqual((before.gap, before.added, before.remaining_gap), (480, 0, 480))
        self.assertEqual([row.gap for row in before.rows], [240, 240, 0, 0, 0])
        self.assertEqual(before.rows[0].uncovered, ((540, 780),))
        after = coverage(self.north + self.other, self.shifts)
        self.assertEqual((after.gap, after.added, after.remaining_gap), (480, 480, 0))
        self.assertEqual(after.rows[0].uncovered, ())
        self.assertEqual(before, coverage(self.north + self.other))

    def test_only_the_intersection_with_the_shortage_counts(self):
        late = replace(self.shifts[0], start=600, end=900)
        duplicate_time = replace(late, provider="second")
        result = coverage(self.north, [late, duplicate_time])
        self.assertEqual(result.added, 150)
        self.assertEqual(result.rows[0].uncovered, ((540, 630),))
        self.assertEqual(result.remaining_gap, 330)

    def test_wrong_area_skill_day_and_unqualified_capacity_do_not_transfer(self):
        for fields in ({"area": "South"}, {"day": "Sunday"}, {"skill": "other"},
                       {"qualified": False}, {"end": 540}, {"start": 790}):
            with self.subTest(fields=fields):
                shift = replace(self.shifts[0], **fields)
                self.assertEqual(coverage(self.north, [shift]).added, 0)

    def test_prevent_double_allocation_and_invalid_windows(self):
        other = replace(self.shifts[0], area="West")
        with self.assertRaises(ValueError):
            coverage(self.north, [self.shifts[0], other])
        with self.assertRaises(ValueError):
            coverage(self.north * 2)
        with self.assertRaises(ValueError):
            replace(self.shifts[0], start=810)
        with self.assertRaises(ValueError):
            replace(self.north[0], gap_start=1320)
        with self.assertRaises(ValueError):
            replace(self.north[0], capacity=-1)


class ProspectTests(TestCase):
    def setUp(self):
        self.near = Prospect("north-1", "Nearby", 5, 1, 20, 5, 4, 6)
        self.far = Prospect("north-2", "Near office", 25, 1, 20, 5, 8, 7)
        self.options = dict(spare=60, hourly_cost=120, net_per_visit=110)

    def test_individually_feasible_stops_compete_for_one_spare_hour(self):
        result = compare_prospects([self.far, self.near], combined_detour=28, **self.options)
        near, far = result.options
        self.assertEqual([near.detour, far.detour], [5, 25])
        self.assertEqual([near.remaining, far.remaining], [30, 10])
        self.assertTrue(near.fits and far.fits)
        both = result.combined
        self.assertFalse(both.fits)
        self.assertEqual((both.detour, both.minutes, both.remaining, both.shortfall), (28, 78, 0, 18))
        self.assertEqual(both.economics.revenue, 220)
        self.assertEqual(both.economics.contribution, 52)
        self.assertEqual(both.economics.cost, 181)
        self.assertEqual(both.economics.profit, 39)
        self.assertEqual(both.break_even, 2)

    def test_joint_route_requires_its_own_detour_and_can_fit_exactly(self):
        stops = [self.near, self.far]
        self.assertIsNone(compare_prospects(stops, **self.options).combined)
        result = compare_prospects(stops, spare=78, hourly_cost=120, net_per_visit=110, combined_detour=28)
        self.assertTrue(result.combined.fits)
        self.assertEqual(result.combined.remaining, 0)

    def test_physical_site_deduplication_and_active_exclusions(self):
        active = replace(self.near, site="served")
        alias = replace(self.near, name="Other listing")
        unavailable = replace(self.far, site="not-cleared", eligible=False)
        listings = [active, alias, self.near, unavailable, self.far]
        result = compare_prospects(listings, active=("served",), combined_detour=28, **self.options)
        self.assertEqual([o.sites for o in result.options], [("north-1",), ("north-2",)])
        self.assertEqual(result.duplicates, ("north-1",))
        self.assertEqual(set(result.excluded), {"served", "not-cleared"})
        self.assertEqual(result.combined.visits, 2)

    def test_conflicting_aliases_need_review_and_cannot_create_a_joint_route(self):
        conflict = replace(self.near, detour=50)
        for listings in ([conflict, self.near, self.far], [self.near, conflict, self.far]):
            result = compare_prospects(listings, combined_detour=28, **self.options)
            self.assertIn("review", result.excluded[self.near.site])
            self.assertEqual(len(result.options), 1)
            self.assertIsNone(result.combined)

    def test_provider_fit_precedes_drive_and_break_even_includes_contact(self):
        expensive = replace(self.near, contact=60)
        result = compare_prospects([expensive, self.far], **self.options)
        self.assertEqual(result.options[0].sites, (self.far.site,))
        self.assertIsNone(result.options[1].break_even)
        self.assertEqual(result.options[0].break_even, 2)
        empty = replace(self.near, visits=0)
        zero = compare_prospects([empty], **self.options).options[0]
        self.assertIsNone(zero.break_even)
        self.assertIsNone(zero.economics.margin_percent)

    def test_example_economics_count_direct_and_allocated_cost_once(self):
        site = Prospect("example", "Example stop", 30, 12, 20, 20, 140, Decimal("180"))
        option = compare_prospects([site], **self.options).options[0]
        self.assertEqual(option.minutes, 290)
        self.assertEqual((option.economics.revenue, option.economics.contribution,
                          option.economics.profit), (1320, 600, 420))
        self.assertEqual(option.economics.margin_percent, Decimal("31.82"))
        self.assertEqual(option.break_even, 6)

    def test_invalid_costs_and_references_fail_before_comparison(self):
        for value in (-1, 1.5, True, Decimal("Infinity")):
            with self.subTest(value=value), self.assertRaises(ValueError):
                replace(self.near, direct_cost=value)
        with self.assertRaises(ValueError):
            replace(self.far, site=" ")
        with self.assertRaises(ValueError):
            replace(self.near, contact=0)
        with self.assertRaises(ValueError):
            compare_prospects([self.near], active="north-1", **self.options)
        with self.assertRaises(ValueError):
            compare_prospects([self.near, self.far], combined_detour=-5, **self.options)
