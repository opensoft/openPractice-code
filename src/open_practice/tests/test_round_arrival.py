from dataclasses import FrozenInstanceError, replace
from datetime import date
from unittest import TestCase

from open_practice.group_scheduling import Segment
from open_practice.round_arrival import Forecast, forecast


MONDAY = date(2027, 1, 11)
KIM = Segment(MONDAY, "Kim", 25, "on-demand", confirmed=True, start=560)
VISIT = ((570, 585),)


class RoundArrivalTests(TestCase):
    def test_late_departure_uses_ten_spare_minutes_then_puts_five_at_risk(self):
        # Kim has 09:20–09:45 for a 09:30 visit. She departs at 09:15 instead of 09:00.
        result = forecast(KIM, VISIT, outbound=15, departed=555)
        self.assertEqual(result, Forecast(540, 565, 575, (575,), 5))
        self.assertEqual(VISIT, ((570, 585),))
        self.assertEqual((KIM.start, KIM.minutes), (560, 25))
        with self.assertRaises(FrozenInstanceError):
            result.overrun = 0

    def test_only_nominal_arrival_affects_the_visit_schedule(self):
        self.assertEqual(forecast(KIM, VISIT, outbound=15), Forecast(540, 550, 560, (570,), 0))
        # The late end of the range would exceed the segment, but the estimate fits exactly.
        result = forecast(KIM, VISIT, outbound=15, departed=550, uncertainty=20)
        self.assertEqual(result, Forecast(540, 550, 585, (570,), 0))

    def test_actual_arrival_replaces_estimate_and_collapses_uncertainty(self):
        result = forecast(KIM, VISIT, outbound=15, departed=555, arrived=575, uncertainty=30)
        self.assertEqual(result, Forecast(540, 575, 575, (580,), 10))
        early = forecast(KIM, VISIT, outbound=15, arrived=530)
        self.assertEqual(early, Forecast(540, 530, 530, (570,), 0))

    def test_adjacent_visits_carry_delay_until_gaps_absorb_it(self):
        segment = replace(KIM, start=540, minutes=85)
        visits = ((540, 555), (555, 570), (575, 590), (610, 625))
        result = forecast(segment, visits, outbound=10, setup=10, arrived=545)
        self.assertEqual(result, Forecast(520, 545, 545, (555, 570, 585, 610), 0))
        later = forecast(segment, visits, outbound=10, setup=10, arrived=565)
        self.assertEqual((later.starts, later.overrun), ((575, 590, 605, 620), 10))

    def test_no_setup_or_drive_and_midnight_reports_are_valid(self):
        segment = replace(KIM, start=0, minutes=15)
        result = forecast(segment, ((0, 15),), outbound=0, setup=0, uncertainty=0, departed=0)
        self.assertEqual(result, Forecast(0, 0, 0, (0,), 0))
        self.assertEqual(forecast(KIM, VISIT, outbound=15, arrived=0).starts, (570,))
        self.assertEqual(forecast(KIM, VISIT, outbound=15, departed=0).earliest, 10)

    def test_delay_past_midnight_preserves_the_overrun(self):
        segment = replace(KIM, start=1425, minutes=15)
        result = forecast(segment, ((1425, 1440),), outbound=15, departed=1430)
        self.assertEqual(result, Forecast(1405, 1440, 1450, (1450,), 25))

    def test_reject_invalid_segment_or_departure_before_midnight(self):
        for segment in (None, replace(KIM, confirmed=False), replace(KIM, minutes=0)):
            with self.subTest(segment=segment), self.assertRaises(ValueError):
                forecast(segment, VISIT, outbound=15)
        with self.assertRaises(ValueError):
            forecast(KIM, VISIT, outbound=556)

    def test_reject_invalid_actual_events_and_durations(self):
        for field in ("departed", "arrived", "outbound", "setup", "uncertainty"):
            for value in (-1, True, 1.5, "5", 1441):
                with self.subTest(field=field, value=value), self.assertRaises(ValueError):
                    forecast(KIM, VISIT, **{"outbound": 15, field: value})
        for field in ("departed", "arrived"):
            with self.subTest(field=field), self.assertRaises(ValueError):
                forecast(KIM, VISIT, outbound=15, **{field: 1440})
        with self.assertRaises(ValueError):
            forecast(KIM, VISIT, outbound=15, departed=550, arrived=549)

    def test_reject_empty_malformed_unordered_overlapping_and_outside_visits(self):
        cases = ((), None, list(VISIT), (None,), ((570,),), ((570, 575, 580),),
                 ((560, 560),), ((570, 565),), ((False, 570),), ((570, 580.0),),
                 ((559, 565),), ((575, 586),), ((575, 585), (560, 570)),
                 ((560, 575), (574, 585)))
        for visits in cases:
            with self.subTest(visits=visits), self.assertRaises(ValueError):
                forecast(KIM, visits, outbound=15)
