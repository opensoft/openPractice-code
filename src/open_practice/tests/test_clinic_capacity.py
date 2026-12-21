"""Synthetic family scheduling against protected rounds on the same calendar."""

from dataclasses import replace
from datetime import date
from types import SimpleNamespace
from unittest import TestCase

from open_practice.clinic_capacity import clinic_windows
from open_practice.group_scheduling import GroupSchedule, Visit, Window
from open_practice.relief_coverage import Candidate
from open_practice.rounds_simulator import Block
from open_practice.standing_capacity import Window as RoundsWindow


MON = date(2027, 1, 4)
WED = date(2027, 1, 6)
CLINIC = Window(MON, "clinic", "Lee", 480, 780, ("adult", "child"), ("assistant",))
FAMILY = (Visit("parent", 30, "adult"), Visit("child", 30, "child", ("assistant",)))


def hold(start, minutes, *, day=MON, provider="Lee", mode="fixed", confirmed=True, buffer=0):
    block = Block(provider, minutes, "home", "office", frozenset({"private-site"}), buffer=buffer)
    return RoundsWindow(day, mode, Candidate(block, start, confirmed))


class ClinicCapacityTests(TestCase):
    def test_full_trip_is_protected_without_exposing_routes_or_changing_clinic_terms(self):
        windows = (CLINIC, replace(CLINIC, site="west", resources=()))
        trip = hold(540, 180, buffer=10)
        result = clinic_windows(iter(windows), iter((trip,)))
        self.assertEqual(result, tuple(part for w in windows for part in
                                       (replace(w, end=540), replace(w, start=720))))
        for private in ("home", "office", "private-site"):
            self.assertNotIn(private, repr(result))
        self.assertEqual(clinic_windows(windows, ()), windows)

    def test_only_matching_provider_and_local_date_lose_capacity(self):
        kim = replace(CLINIC, provider="Kim")
        later = replace(CLINIC, day=WED)
        reservations = (hold(480, 300), hold(600, 180, day=WED, provider="Kim"))
        self.assertEqual(clinic_windows((CLINIC, kim, later), reservations), (kim, later))

    def test_pending_reservations_stay_protected_for_every_mode(self):
        for mode in ("fixed", "flexible", "on-demand"):
            with self.subTest(mode=mode):
                pending = hold(470, 340, mode=mode, confirmed=False)
                self.assertEqual(clinic_windows((CLINIC,), (pending,)), ())

    def test_unsorted_overlapping_duplicate_and_adjacent_blocks_leave_only_real_gaps(self):
        holds = (hold(750, 90), hold(600, 60), hold(540, 30), hold(550, 10),
                 hold(560, 40), hold(460, 30), hold(540, 30))
        self.assertEqual(clinic_windows((CLINIC,), holds),
                         (replace(CLINIC, start=490, end=540), replace(CLINIC, start=660, end=750)))

    def test_touching_endpoints_and_midnight_are_valid(self):
        holds = (hold(0, 480), hold(780, 660))
        self.assertEqual(clinic_windows((CLINIC,), holds), (CLINIC,))
        all_day = replace(CLINIC, start=0, end=1440)
        self.assertEqual(clinic_windows((all_day,), (hold(0, 1440),)), ())
        self.assertEqual(clinic_windows((), holds), ())

    def test_invalid_inputs_including_an_overnight_block_fail_before_returning_capacity(self):
        wrong = SimpleNamespace(provider="Lee", transition=0)
        invalid = RoundsWindow(MON, "fixed", Candidate(wrong, 540, True))
        for windows, reserved in (
            (None, ()), ((CLINIC,), ""), ((hold(540, 60),), ()), ((CLINIC,), (CLINIC,)),
            ((CLINIC,), (invalid,)), ((CLINIC,), (hold(1380, 61, day=WED),)),
        ):
            with self.subTest(windows=windows, reserved=reserved), self.assertRaises(ValueError):
                clinic_windows(windows, reserved)

    def test_family_confirmation_rechecks_new_hold_then_offers_both_free_edges(self):
        reserved = []
        schedule = GroupSchedule("practice", authorize=lambda *_: True,
                                 windows=lambda: clinic_windows((CLINIC,), reserved))

        def choices():
            return schedule.family_options("parent", "clinic", FAMILY)

        stale = next(block for block in choices() if block.start == 495)
        reserved.append(hold(540, 180, buffer=10))
        with self.assertRaises(ValueError):
            schedule.confirm("parent", stale, "request")
        early, late = choices()
        self.assertEqual([(b.start, b.end) for b in (early, late)], [(480, 540), (720, 780)])
        booked = schedule.confirm("parent", late, "request")
        self.assertEqual([(a.start, a.end) for a in booked], [(720, 750), (750, 780)])
        self.assertEqual(choices(), (early,))
