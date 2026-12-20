from dataclasses import asdict, replace
from datetime import date, timedelta
from unittest import TestCase

from open_practice.group_scheduling import Need, Segment
from open_practice.relief_coverage import Candidate, compare
from open_practice.rounds_eligibility import Credential
from open_practice.rounds_simulator import Block
from open_practice.rounds_travel import Drive


FRIDAY = date(2027, 1, 8)
MONDAY = FRIDAY - timedelta(days=4)


class ReliefCoverageTests(TestCase):
    def setUp(self):
        sites = frozenset({"A"})
        self.local = Candidate(Block("Lee", 95, "office", "office", sites, buffer=10), 540, True)
        self.backup = Candidate(Block("Kim", 120, "home", "office", sites, buffer=15), 540, True, True)
        self.drives = (
            Drive("office", "A", FRIDAY, 540, 600, 10),
            Drive("home", "A", FRIDAY, 540, 600, 15),
            Drive("A", "office", FRIDAY, 555, 600, 20),
            Drive("A", "office", FRIDAY, 600, 720, 25),
        )
        self.credentials = tuple(Credential("P", "A", "rounds", ref, MONDAY) for ref in ("Lee", "Kim"))
        self.needs = (Need("one", "visit", 30), Need("two", "visit", 15), Need("three", "visit", 15))

    def options(self, **changes):
        args = dict(practice="P", site="A", day=FRIDAY, service="rounds",
                    candidates=(self.local, self.backup), needs=self.needs,
                    credentials=self.credentials, estimates=self.drives)
        return compare(**{**args, **changes})

    def test_more_visits_outrank_less_driving_and_net_segment_excludes_reserves(self):
        first, second = self.options(estimates=iter(self.drives), needs=iter(self.needs))
        self.assertEqual((first.provider, second.provider), ("Kim", "Lee"))
        self.assertEqual(first.fits, self.needs)
        self.assertEqual(second.fits, self.needs[:2])
        self.assertEqual(first.segment, Segment(FRIDAY, "Kim", 60, "on-demand", True, 560))
        self.assertEqual((first.travel.outbound, first.travel.inbound), (15, 25))
        self.assertEqual(first.travel.return_at + self.backup.block.buffer, 660)
        self.assertEqual(first.reason, "")
        self.assertEqual(first, self.options()[0])
        self.assertEqual(len(self.needs), 3)

    def test_late_traffic_can_prevent_even_an_exact_fit(self):
        shorter = replace(self.local, block=replace(self.local.block, minutes=90))
        option, = self.options(candidates=[shorter])
        self.assertEqual(option.segment.minutes, 44)
        self.assertEqual(option.fits, self.needs[:1])
        self.assertEqual(option.travel.inbound, 20)

    def test_equal_visit_counts_prefer_less_travel_then_original_order(self):
        candidates = (self.backup, self.local)
        shorter, longer = self.options(candidates=candidates, needs=self.needs[:1])
        self.assertEqual((shorter.provider, longer.provider), ("Lee", "Kim"))
        equal = replace(self.backup, block=replace(self.backup.block, start="office"))
        for order in ((equal, self.local), (self.local, equal)):
            first, second = self.options(candidates=order, needs=self.needs[:1])
            self.assertEqual(first.provider, order[0].block.provider)
            self.assertEqual(second.provider, order[1].block.provider)

    def test_skip_unknown_oversized_and_incompatible_needs_in_supplied_order(self):
        first = Need("first", "rounds", 40)
        restricted = Need("last", "rounds", 15, FRIDAY, "Kim")
        needs = (Need("unknown", "review"), Need("wrong", "exam", 15, MONDAY),
                 Need("large", "rounds", 80), first, Need("later", "exam", 25), restricted)
        kim, lee = self.options(needs=needs)
        self.assertEqual(kim.fits, (first, restricted))
        self.assertEqual(lee.fits, (first,))

    def test_unknown_or_nonmatching_needs_keep_verified_capacity(self):
        cases = ((Need("one", "exam"), "duration"),
                 (Need("one", "exam", 20, MONDAY), "date"),
                 (Need("one", "exam", 20, provider="other"), "provider"),
                 (Need("one", "exam", 70), "time"))
        for need, reason in cases:
            option = self.options(needs=[need])[0]
            self.assertEqual(option.fits, ())
            self.assertIn(reason, option.reason)
            self.assertTrue(option.segment.confirmed)

    def test_deduplicate_unchanged_needs_and_reject_conflicting_details(self):
        first = self.needs[0]
        result = self.options(needs=(first, first))
        self.assertTrue(all(o.fits == (first,) for o in result))
        conflicting = (first, replace(first, minutes=15))
        with self.assertRaises(ValueError):
            self.options(needs=conflicting)

    def test_undated_and_friday_versions_consume_only_one_slot(self):
        first = self.needs[0]
        friday = replace(first, day=FRIDAY)
        for pair in ((first, friday), (friday, first)):
            best, other = self.options(needs=pair)
            self.assertEqual(best.provider, "Lee")
            self.assertEqual(best.fits, (pair[0],))
            self.assertEqual(other.fits, best.fits)
        separate = replace(friday, reference="follow-up", minutes=15)
        self.assertEqual(self.options(needs=(first, separate))[0].fits, (first, separate))
        for conflict in (replace(friday, minutes=10), replace(friday, provider="Lee")):
            with self.assertRaises(ValueError):
                self.options(needs=(first, conflict))

    def test_current_site_and_service_scope_is_mandatory(self):
        for fields in ({"practice": "other"}, {"site": "B"}, {"service": "other"},
                       {"expires": FRIDAY}, {"active": False}, {"start": FRIDAY + timedelta(days=1)}):
            credential = replace(self.credentials[0], **fields)
            with self.subTest(fields=fields):
                option, = self.options(candidates=[self.local], credentials=[credential])
                self.assertIn("credential", option.reason)
                self.assertIsNone(option.segment)
                self.assertIsNone(option.travel)
                self.assertFalse(option.fits)

    def test_unconfirmed_leave_and_roster_restrictions_cannot_supply_capacity(self):
        pending = replace(self.local, confirmed=False)
        ineligible = replace(self.local, block=replace(self.local.block, eligible_sites=frozenset()))
        for candidate, reason in ((pending, "unconfirmed"), (ineligible, "ineligible")):
            option, = self.options(candidates=[candidate])
            self.assertIn(reason, option.reason)
            self.assertIsNone(option.segment)
        active, absent = self.options(leave=[("Kim", FRIDAY), ("Lee", MONDAY)])
        self.assertEqual(active.provider, "Lee")
        self.assertIn("leave", absent.reason)
        self.assertIsNone(absent.travel)

    def test_route_permission_and_missing_return_leg_are_not_assumed(self):
        denied = replace(self.backup, home_allowed=False)
        option, = self.options(candidates=[denied])
        self.assertIn("permission", option.reason)
        self.assertIsNone(option.travel)
        for endpoint in ("home", "office"):
            self.assertNotIn(endpoint, repr(asdict(option)))
            self.assertNotIn(endpoint, repr(asdict(self.options()[0])))
        for unavailable in self.options(estimates=self.drives[:2]):
            self.assertIn("travel", unavailable.reason)
            self.assertIsNone(unavailable.segment)

    def test_nonzero_transitions_and_invalid_data_are_rejected(self):
        block = replace(self.local.block, transition=5)
        with self.assertRaises(ValueError):
            Candidate(block, 540, True)
        with self.assertRaises(ValueError):
            replace(self.local, confirmed=1)
        with self.assertRaises(ValueError):
            replace(self.local, start=1440)
        with self.assertRaises(ValueError):
            self.options(setup=-1)
        with self.assertRaises(ValueError):
            self.options(leave=[("Kim", "Friday")])
