"""Recurring capacity is shared by all selected residents at this site."""

from dataclasses import replace
from datetime import datetime, timedelta, timezone
from unittest import TestCase
from unittest.mock import Mock

from open_practice.group_scheduling import Need, Segment
from open_practice.patient_portal.accounts import PortalAccounts
from open_practice.patient_portal.roster import FacilityRoster, ServicePeriod
from open_practice.patient_portal.roster_series import RosterSeries, SeriesDemand, Supply
from open_practice.recurring_rounds import Pattern


class RosterSeriesTests(TestCase):
    def setUp(self):
        self.now = datetime(2027, 1, 11, 8, tzinfo=timezone.utc)
        self.store = PortalAccounts(clock=lambda: self.now)
        self.roster = FacilityRoster(clock=lambda: self.now)
        self.session = self.store.sign_in("coordinator", verified=True)
        self.grant = self.store.add_login("coordinator", "p", "facility", "org", site="north",
                                          evidence="verified", operations={"roster", "schedule"})
        self.selection = self.session.switch(self.grant.id)
        self.people = ("one", "two", "three", "four")
        day = self.now.date()
        pattern = Pattern(day, (0, 2, 4), count=3)
        demands = []
        for person in self.people:
            admission = self.roster.admit(person, ServicePeriod("p", "org", "north", person, self.now))
            demands.append(SeriesDemand(admission, Need(person, "weekly", 60), pattern))
        self.windows = (
            Segment(day, "a", 180, start=540, confirmed=True),
            Segment(day + timedelta(days=2), "a", 120, "flexible", start=540, confirmed=True),
            Segment(day + timedelta(days=4), "a", 180, "on-demand", start=540),
        )
        self.supply = Supply("p", "org", "north", "UTC", tuple(demands), self.windows)
        self.read = Mock(side_effect=lambda grant, periods: self.supply)
        self.eligible = Mock(return_value=True)
        self.series = RosterSeries(self.store, self.roster, read=self.read, eligible=self.eligible)

    def preview(self):
        return self.series.preview(self.session, self.selection, self.people)

    def test_provider_minutes_are_consumed_once_and_friday_requires_confirmation(self):
        rows = self.preview()
        self.assertEqual(rows, self.preview())
        self.assertEqual(len(rows), 12)
        monday, wednesday, friday = [rows[i::3] for i in range(3)]
        self.assertEqual([r.segment.start for r in monday if r.segment], [540, 600, 660])
        self.assertEqual([r.segment.start for r in wednesday if r.segment], [540, 600])
        self.assertTrue(all(r.status == "pending" and "On-demand" in r.reason for r in friday))
        self.assertEqual([w.minutes for w in self.windows], [180, 120, 180])
        self.supply = replace(self.supply, remaining=(*self.windows[:2], replace(self.windows[2], confirmed=True)))
        self.assertEqual(sum(r.status == "available" for r in self.preview()[2::3]), 3)

    def test_parallel_eligible_provider_covers_the_fourth_resident(self):
        extra = replace(self.windows[0], provider="b", minutes=60)
        self.supply = replace(self.supply, remaining=self.windows + (extra,))
        self.eligible.side_effect = lambda d, s: s.provider == "a" or d.need.patient == "four"
        monday = self.preview()[::3]
        self.assertEqual([r.segment.provider for r in monday], ["a", "a", "a", "b"])
        self.assertEqual(monday[-1].segment.start, 540)
        self.supply = replace(self.supply, remaining=self.windows + (replace(extra, provider="a"),))
        with self.assertRaises(ValueError):
            self.preview()

    def test_allocate_scarce_provider_first_without_reordering_the_display(self):
        extra = replace(self.windows[0], provider="b", minutes=60)
        self.supply = replace(self.supply, remaining=self.windows + (extra,))
        self.eligible.side_effect = lambda d, s: s.provider == "a" or d.need.patient == "one"
        monday = self.preview()[::3]
        self.assertEqual([r.segment.provider for r in monday], ["b", "a", "a", "a"])
        self.assertEqual(tuple(r.need.patient for r in monday), self.people)

    def test_equally_constrained_residents_can_reassign_an_earlier_provider(self):
        choices = {"one": ("a", "b"), "two": ("a", "c"), "three": ("a", "c")}
        self.eligible.side_effect = lambda d, s: s.provider in choices[d.need.patient]
        windows = tuple(replace(self.windows[0], minutes=60, provider=p) for p in ("a", "b", "c"))
        self.people = self.people[:3]
        self.supply = replace(self.supply, remaining=windows, demand=self.supply.demand[:3])
        for _ in range(2):
            monday = self.preview()[::3]
            assigned = {r.need.patient: r.segment.provider for r in monday}
            self.assertEqual(set(assigned.values()), {"a", "b", "c"})
            self.assertEqual(assigned["one"], "b")
            self.people = self.people[::-1]
            self.supply = replace(self.supply, demand=self.supply.demand[::-1])

    def test_short_constrained_visit_keeps_the_longer_block_intact(self):
        first, second, third, fourth = self.supply.demand
        third = replace(third, need=replace(third.need, minutes=30, provider="a"))
        window = replace(self.windows[0], minutes=60)
        windows = (window, replace(window, start=660, minutes=30), replace(window, provider="b"))
        self.supply = replace(self.supply, remaining=windows, demand=(first, second, third, fourth))
        monday = self.preview()[::3]
        self.assertEqual([r.status for r in monday], ["available", "available", "available", "pending"])
        self.assertEqual(monday[2].segment.start, 660)

    def test_window_already_underway_and_late_response(self):
        self.now = self.now.replace(hour=9, minute=5, second=1)
        monday = self.preview()[::3]
        self.assertEqual([r.segment.start for r in monday if r.segment], [546, 606])

        def advance(demand, window):
            self.now = self.now.replace(hour=10)
            return True

        self.eligible.side_effect = advance
        with self.assertRaisesRegex(ValueError, "Refresh"):
            self.preview()

    def test_spacing_applies_across_days_but_only_after_actual_allocation(self):
        first, *rest = self.supply.demand
        first = replace(first, pattern=replace(first.pattern, min_days=3))
        self.supply = replace(self.supply, demand=(first, *rest))
        self.assertIn("spacing", self.preview()[1].reason)
        self.supply = replace(self.supply, remaining=self.windows[1:])
        self.assertEqual(self.preview()[1].status, "available")

    def test_unknown_duration_and_existing_occurrence_use_no_extra_capacity(self):
        first, second, *rest = self.supply.demand
        first = replace(first, need=replace(first.need, minutes=None))
        second = replace(second, prior=(replace(second.need, day=self.now.date()),))
        self.supply = replace(self.supply, demand=(first, second, *rest))
        monday = self.preview()[::3]
        self.assertEqual([r.status for r in monday], ["pending", "existing", "available", "available"])
        self.assertEqual(monday[2].segment.start, 540)

    def test_full_interval_must_precede_discharge(self):
        first, second, *rest = self.supply.demand
        updated = []
        for demand, minutes in ((first, 119), (second, 120)):
            period = self.roster.discharge("end-" + demand.need.patient, demand.admission,
                                           at=self.now + timedelta(minutes=minutes))
            updated.append(replace(demand, admission=period))
        self.supply = replace(self.supply, demand=(*updated, *rest))
        rows = self.preview()
        self.assertEqual([r.status for r in rows[:6]], ["pending"] * 3 + ["available", "pending", "pending"])

    def test_transfer_or_withdrawal_during_lookup_withholds_the_whole_preview(self):
        def transfer(grant, periods):
            self.roster.transfer("move", periods[0], "org", "other", at=self.now + timedelta(minutes=1))
            return self.supply

        self.read.side_effect = transfer
        with self.assertRaises(PermissionError):
            self.preview()
        self.read.reset_mock()
        self.store.revoke(self.grant.id)
        with self.assertRaises(PermissionError):
            self.preview()
        self.read.assert_not_called()

    def test_wrong_site_and_out_of_roster_members_do_not_receive_supply(self):
        with self.assertRaises(PermissionError):
            self.series.preview(self.session, self.selection, ("one", "missing"))
        self.read.assert_not_called()
        self.supply = replace(self.supply, site="other")
        with self.assertRaises(PermissionError):
            self.preview()
        self.eligible.assert_not_called()
