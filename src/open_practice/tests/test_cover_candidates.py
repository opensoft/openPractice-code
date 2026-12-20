from dataclasses import FrozenInstanceError, asdict, replace
from datetime import date, datetime, timedelta, timezone
from unittest import TestCase

from open_practice.cover_candidates import SplitOption, best_split_cover, compare_cover
from open_practice.group_scheduling import Need, Segment
from open_practice.relief_coverage import Candidate
from open_practice.rounds_eligibility import Credential
from open_practice.rounds_simulator import Block
from open_practice.rounds_travel import Capacity, Drive
from open_practice.standing_book import Reservation


MON = date(2027, 1, 4)
ON_DEMAND = "on-demand"
TUE = MON + timedelta(days=1)
ADMITTED = datetime(2026, 12, 1, tzinfo=timezone.utc)
FIRST = Reservation(Need("R1", "exam", 15, MON), ADMITTED, "Lee", 500, 515)
LAST = Reservation(Need("R2", "exam", 15, MON), ADMITTED, "Lee", 530, 545)
SITES = frozenset({"A"})
KIM = Candidate(Block("Kim", 95, "home", "north", SITES, buffer=10), 480, True, True)
ARI = Candidate(Block("Ari", 130, "office", "office", SITES, buffer=10), 480, True)
DRIVES = (
    Drive("home", "A", MON, 480, 500, 15),
    Drive("A", "north", MON, 500, 600, 20),
    Drive("office", "A", MON, 480, 500, 8),
    Drive("A", "office", MON, 490, 630, 40),
)
CREDENTIALS = tuple(Credential("P", "A", "rounds", name, MON) for name in ("Lee", "Ari", "Kim"))


def compare(**changes):
    args = dict(practice="P", site="A", service="rounds", originals=(LAST, FIRST),
                candidates=(ARI, KIM), credentials=CREDENTIALS, estimates=DRIVES)
    return compare_cover(**{**args, **changes})


class CoverCandidateTests(TestCase):
    def test_shortest_total_drive_first_and_original_provider_omitted(self):
        original = replace(KIM, block=replace(KIM.block, provider="Lee"))
        options = compare(candidates=iter((ARI, original, KIM)),
                          credentials=iter(CREDENTIALS), estimates=iter(DRIVES))
        self.assertIsInstance(options, tuple)
        kim, ari = options
        self.assertEqual((kim.provider, ari.provider), ("Kim", "Ari"))
        self.assertEqual(kim.segment, Segment(MON, "Kim", 45, ON_DEMAND, True, 500))
        self.assertEqual(kim.travel, Capacity(500, 45, 15, 20, 565, False))
        self.assertEqual((kim.reason, ari.reason), ("", ""))
        self.assertEqual(compare(candidates=(original,)), ())
        with self.assertRaises(FrozenInstanceError):
            kim.reason = "changed"
        for ref in ("home", "north", "office", "R1", "R2"):
            self.assertNotIn(ref, repr([asdict(o) for o in options]))

    def test_shorter_trip_with_enough_total_minutes_cannot_shift_either_visit(self):
        late = replace(KIM, start=481)
        short = replace(KIM, block=replace(KIM.block, minutes=94))
        for candidate in (late, short):
            ari, rejected = compare(candidates=(candidate, ARI))
            self.assertEqual(ari.provider, "Ari")
            self.assertIsNone(rejected.segment)
            self.assertIsNone(rejected.travel)
            self.assertIn("time", rejected.reason)

    def test_required_provider_on_one_visit_blocks_whole_substitution(self):
        for provider in ("Lee", "Kim"):
            locked = replace(LAST, need=replace(LAST.need, provider=provider))
            for option in compare(originals=(FIRST, locked)):
                self.assertIn("provider", option.reason)
                self.assertIsNone(option.segment)
                self.assertIsNone(option.travel)

    def test_other_work_conflicts_during_drives_setup_gap_visits_and_buffer(self):
        for minute in (480, 495, 500, 520, 544, 545, 565, 574):
            with self.subTest(minute=minute):
                busy = Segment(MON, "Kim", 1, start=minute, confirmed=True)
                ari, kim = compare(busy=iter((busy,)))
                self.assertEqual(ari.provider, "Ari")
                self.assertIn("commitment", kim.reason)
                self.assertIsNone(kim.segment)
                self.assertIsNone(kim.travel)

    def test_half_open_boundaries_and_unrelated_commitments_are_safe(self):
        busy = (Segment(MON, "Kim", 30, start=450), Segment(MON, "Kim", 30, start=575),
                Segment(MON, "Kim", 0, start=520), Segment(TUE, "Kim", 60, start=500),
                Segment(MON, "Lee", 60, start=500))
        self.assertEqual(compare(busy=busy), compare())

    def test_recheck_eligibility_confirmation_leave_and_return_route(self):
        cases = (
            ({"practice": "other"}, "credential"),
            ({"candidates": (replace(KIM, confirmed=False),)}, "unconfirmed"),
            ({"candidates": (replace(KIM, home_allowed=False),)}, "permission"),
            ({"leave": (("Kim", MON),)}, "leave"),
            ({"estimates": DRIVES[:1]}, "travel"),
            ({"setup": 6}, "time"),
        )
        for change, reason in cases:
            with self.subTest(reason=reason):
                option, = compare(**{"candidates": (KIM,), **change})
                self.assertIn(reason, option.reason)
                self.assertIsNone(option.segment)
                self.assertIsNone(option.travel)

    def test_reject_ambiguous_candidates_and_invalid_originals(self):
        second = replace(KIM, start=490)
        with self.assertRaisesRegex(ValueError, "one candidate"):
            compare(candidates=(KIM, second))
        for originals in ((), (FIRST, FIRST), (FIRST, replace(LAST, provider="other")),
                          (FIRST, replace(LAST, need=replace(LAST.need, day=TUE))),
                          (replace(FIRST, end=516),), (replace(FIRST, need=replace(FIRST.need, day=None)),)):
            with self.subTest(originals=originals), self.assertRaises(ValueError):
                compare(originals=originals)


MIDDLE = Reservation(Need("R3", "exam", 15, MON), ADMITTED, "Lee", 515, 530)
EARLY = replace(KIM, block=replace(KIM.block, minutes=80))  # 500 to 530
LATE = replace(ARI, start=495)  # 508 to 575


def split(**changes):
    args = dict(practice="P", site="A", service="rounds", originals=(LAST, FIRST, MIDDLE),
                candidates=(LATE, EARLY), credentials=CREDENTIALS, estimates=DRIVES)
    return best_split_cover(**{**args, **changes})


class SplitCoverTests(TestCase):
    def test_chronological_segments_and_one_drive_per_provider_with_earliest_handoff(self):
        result = split(candidates=iter((LATE, EARLY)), credentials=iter(CREDENTIALS), estimates=iter(DRIVES))
        kim = Segment(MON, "Kim", 30, ON_DEMAND, True, 500)
        ari = Segment(MON, "Ari", 67, ON_DEMAND, True, 508)
        self.assertEqual(result, SplitOption((kim, ari, ari), 35 + 48))
        self.assertEqual(result, split(originals=(FIRST, MIDDLE, LAST), cap=3))
        with self.assertRaises(FrozenInstanceError):
            result.driving = 0

    def test_cheapest_individual_trips_cannot_leave_the_middle_visit_uncovered(self):
        short = replace(EARLY, block=replace(EARLY.block, minutes=65))  # Ends at 515.
        longer = replace(ARI, block=replace(ARI.block, provider="Bo", minutes=100))
        fast = replace(KIM, block=replace(KIM.block, provider="Eli", end="east"), start=496)
        drives = (*DRIVES, Drive("A", "east", MON, 500, 610, 5))
        staff = CREDENTIALS + tuple(Credential("P", "A", "rounds", name, MON) for name in ("Bo", "Eli"))
        self.assertIsNone(split(candidates=(fast, short), credentials=staff, estimates=drives))
        result = split(candidates=(fast, short, LATE, longer), credentials=staff, estimates=drives)
        self.assertEqual([s.provider for s in result.segments], ["Bo", "Bo", "Eli"])
        self.assertEqual(result.driving, 48 + 20)

    def test_equal_drives_preserve_roster_order(self):
        other = replace(EARLY, block=replace(EARLY.block, provider="Jo"))
        staff = (*CREDENTIALS, Credential("P", "A", "rounds", "Jo", MON))
        for first, second in ((EARLY, other), (other, EARLY)):
            result = split(candidates=(first, LATE, second), credentials=staff)
            self.assertEqual(result.segments[0].provider, first.block.provider)

    def test_single_substitute_takes_priority_and_original_clinician_is_omitted(self):
        self.assertIsNone(split(candidates=(ARI, EARLY)))
        whole = replace(ARI, block=replace(ARI.block, provider="Pat"))
        staff = (*CREDENTIALS, Credential("P", "A", "rounds", "Pat", MON))
        candidates = (EARLY, LATE, whole)
        self.assertIsNone(split(candidates=candidates, credentials=staff))
        self.assertEqual(split(candidates=candidates, credentials=staff, leave=(("Pat", MON),)), split())
        original = replace(whole, block=replace(whole.block, provider="Lee"))
        self.assertEqual(split(candidates=(original, EARLY, LATE)), split())

    def test_cap_and_restricted_visits_never_allow_partial_coverage(self):
        for cap in (-1, 0, 1):
            self.assertIsNone(split(cap=cap))
        with self.assertRaises(ValueError):
            split(cap=2.5)
        for provider in ("Lee", "Ari", "Kim"):
            locked = replace(MIDDLE, need=replace(MIDDLE.need, provider=provider))
            self.assertIsNone(split(originals=(FIRST, locked, LAST)))
        self.assertIsNone(split(originals=(FIRST,)))
        self.assertIsNone(split(candidates=(EARLY,)))
        self.assertIsNone(split(candidates=()))

    def test_each_trip_needs_current_eligibility_and_both_drives(self):
        cases = (
            {"candidates": (EARLY, replace(LATE, confirmed=False))},
            {"candidates": (replace(EARLY, home_allowed=False), LATE)},
            {"credentials": CREDENTIALS[:-1]}, {"practice": "other"}, {"site": "B"},
            {"leave": iter((("Ari", MON),))}, {"setup": 6},
            {"estimates": DRIVES[1:]}, {"estimates": DRIVES[:-1]},
        )
        for changes in cases:
            with self.subTest(changes=changes):
                self.assertIsNone(split(**changes))

    def test_commitments_block_whole_trips_including_travel_setup_and_buffer(self):
        for provider, start in (("Kim", 480), ("Kim", 497), ("Kim", 551),
                                ("Ari", 495), ("Ari", 550), ("Ari", 624)):
            with self.subTest(provider=provider, start=start):
                busy = Segment(MON, provider, 1, confirmed=True, start=start)
                self.assertIsNone(split(busy=iter((busy,))))
        clear = (Segment(MON, "Kim", 5, start=475), Segment(MON, "Ari", 10, start=625),
                 Segment(TUE, "Kim", 30, start=500), Segment(MON, "Ari", 0, start=500))
        self.assertEqual(split(busy=clear), split())

    def test_reject_invalid_day_and_duplicate_substitute(self):
        with self.assertRaises(ValueError):
            split(originals=(FIRST, FIRST))
        with self.assertRaises(ValueError):
            split(candidates=(EARLY, KIM, LATE))
