from dataclasses import replace
from datetime import date, datetime
from decimal import Decimal
from unittest import TestCase

from open_practice.coverage_pricing import Calendar, MarginOverride, Reservation, simulate_coverage


class CoveragePricingTests(TestCase):
    def setUp(self):
        self.reserve = Reservation(120, 40, 20, 120, 15, 30)
        self.year = Calendar(2027)
        self.terms = dict(facility="A", version=1, source="Synthetic practice assumptions")

    def estimate(self, *, calendar=None, reserve=None, margin=25, **changes):
        return simulate_coverage(reserve or self.reserve, calendar or self.year, margin,
                                 **{**self.terms, **changes})

    def test_zero_visits_protect_the_full_commitment(self):
        result = self.estimate()
        self.assertEqual(result.rounds, 52)
        self.assertEqual((result.dates[0], result.dates[-1]), (date(2027, 1, 5), date(2027, 12, 28)))
        self.assertTrue(all(day.weekday() == 1 for day in result.dates))
        self.assertEqual(result.economics.revenue, 0)
        self.assertEqual((result.cost, result.annual_cost), (405, 21060))
        self.assertEqual((result.quote.per_round, result.quote.monthly), (540, 2340))
        self.assertEqual((result.quote.round_fees, result.quote.retainer_fees), (28080, 28080))
        self.assertEqual((result.round_profit, result.retainer_profit), (7020, 7020))
        self.assertEqual(result.rounding_difference, 0)
        self.assertEqual((result.reservation, result.source, result.version),
                         (self.reserve, self.terms["source"], 1))

    def test_four_and_five_round_months_reconcile_to_each_alternative(self):
        result = self.estimate()
        january, march = result.months[0], result.months[2]
        self.assertEqual((january.rounds, january.round_fees, january.retainer_fees), (4, 2160, 2340))
        self.assertEqual((march.rounds, march.round_fees, march.retainer_fees), (5, 2700, 2340))
        self.assertEqual([m.month for m in result.months], list(range(1, 13)))
        self.assertEqual(sum(m.cost for m in result.months), result.annual_cost)
        self.assertEqual(sum(m.round_fees for m in result.months), result.quote.round_fees)
        self.assertEqual(sum(m.retainer_fees for m in result.months), result.quote.retainer_fees)

    def test_fifty_three_tuesdays_including_year_end_and_leap_year(self):
        for year in (2030, 2024):
            result = self.estimate(calendar=Calendar(year))
            self.assertEqual((result.rounds, result.quote.monthly), (53, 2385))
            self.assertEqual(result.dates[-1], date(year, 12, 31))
            self.assertEqual((result.annual_cost, result.retainer_profit), (21465, 7155))
        leap_thursday = Calendar(2024, weekday=3)
        self.assertIn(date(2024, 2, 29), leap_thursday.dates)

    def test_holidays_exclusions_and_makeups_count_each_date_once(self):
        closed = [date(2030, 1, 1), date(2030, 1, 8)]
        makeup = date(2030, 1, 9)
        calendar = Calendar(2030, holidays=closed, excluded=(closed[0],),
                            included=(makeup, makeup, date(2030, 1, 15)))
        closed.clear()
        result = self.estimate(calendar=calendar)
        self.assertEqual((result.rounds, result.quote.monthly), (52, 2340))
        self.assertEqual(result.dates[0], makeup)
        self.assertEqual(len(set(result.dates)), result.rounds)

    def test_excluded_month_preserves_full_year_retainer(self):
        january = tuple(d for d in self.year.dates if d.month == 1)
        result = self.estimate(calendar=replace(self.year, excluded=january))
        self.assertEqual(result.rounds, 48)
        self.assertEqual(result.months[0].round_fees, 0)
        self.assertEqual({m.retainer_fees for m in result.months}, {2160})

    def test_zero_margin_and_independent_fee_rounding(self):
        at_cost = self.estimate(margin=0)
        self.assertEqual((at_cost.quote.per_round, at_cost.quote.monthly), (405, 1755))
        self.assertEqual((at_cost.round_profit, at_cost.retainer_profit), (0, 0))
        small = self.estimate(reserve=Reservation(1, 0, 0, 60, 0, 0))
        self.assertEqual((small.quote.per_round, small.quote.monthly), (Decimal("1.34"), Decimal("5.78")))
        self.assertEqual((small.round_profit, small.retainer_profit), (Decimal("17.68"), Decimal("17.36")))
        self.assertEqual(small.rounding_difference, Decimal("0.32"))

    def test_flat_price_can_have_the_larger_annual_rounding_adjustment(self):
        result = self.estimate(reserve=Reservation(1, 0, 0, 60, 0, 0), margin=0)
        self.assertEqual((result.round_profit, result.retainer_profit), (0, Decimal("0.08")))
        self.assertEqual(result.rounding_difference, Decimal("-0.08"))
        self.assertIn("up to cents", result.rounding)

    def test_fractional_cost_survives_calendar_and_monthly_pricing(self):
        reserve = Reservation(50, 10, 5, 140, 15, 30)
        calendar = replace(self.year, excluded=self.year.dates[36:])
        result = self.estimate(reserve=reserve, calendar=calendar, margin=20)
        self.assertEqual(result.quote.per_round, Decimal("245.84"))
        self.assertEqual(result.quote.monthly, Decimal("737.50"))
        self.assertEqual(result.annual_cost, 7080)
        self.assertEqual(result.retainer_profit, 1770)
        self.assertEqual(result.rounding_difference, Decimal("0.24"))

    def test_facility_override_checks_current_authority_and_retains_default(self):
        change = MarginOverride(10, "manager", "Reviewed service area")
        grants = {("manager", "A")}

        def authorize(actor, facility):
            return (actor, facility) in grants

        with self.assertRaises(PermissionError):
            self.estimate(override=change)
        with self.assertRaises(PermissionError):
            self.estimate(override=change, facility="B", authorize=authorize)
        result = self.estimate(override=change, authorize=authorize)
        self.assertEqual((result.override, result.default_margin, result.margin), (change, 25, 10))
        self.assertEqual((result.quote.per_round, result.quote.monthly), (450, 1950))
        grants.clear()
        with self.assertRaises(PermissionError):
            self.estimate(override=change, authorize=authorize)
        self.assertEqual(self.estimate().quote.per_round, 540)

    def test_calendar_and_authority_metadata_fail_closed(self):
        closed = replace(self.year, excluded=self.year.dates)
        with self.assertRaises(ValueError):
            self.estimate(calendar=closed)
        with self.assertRaises(ValueError):
            simulate_coverage(self.reserve, None, 25, **self.terms)
        with self.assertRaises(ValueError):
            Calendar(2027, excluded=None)
        with self.assertRaises(ValueError):
            Calendar(None)
        with self.assertRaises(ValueError):
            Calendar(2027, weekday=7)
        for day in (date(2028, 1, 1), datetime(2027, 1, 5)):
            with self.subTest(day=day), self.assertRaises(ValueError):
                Calendar(2027, holidays=(day,))
        one_day = self.year.dates[:1]
        with self.assertRaises(ValueError):
            Calendar(2027, excluded=one_day, included=one_day)
        with self.assertRaises(ValueError):
            MarginOverride(15, "manager", " ")
        with self.assertRaises(ValueError):
            self.estimate(version=False)
        with self.assertRaises(ValueError):
            self.estimate(source="")

    def test_missing_or_negative_input_cannot_be_masked_by_other_components(self):
        for field in ("on_site", "driving", "setup", "hourly_cost", "vehicle", "overhead"):
            for bad in (-1, None, True):
                reserve = replace(self.reserve, **{field: bad})
                with self.subTest(field=field, bad=bad), self.assertRaises(ValueError):
                    self.estimate(reserve=reserve)
        for bad in (-1, 100, 101, None, Decimal("NaN")):
            with self.subTest(margin=bad), self.assertRaises(ValueError):
                self.estimate(margin=bad)
        change = MarginOverride(100, "manager", "Invalid target")
        with self.assertRaises(ValueError):
            self.estimate(override=change, authorize=lambda actor, facility: True)
