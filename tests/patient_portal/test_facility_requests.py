from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from open_practice.group_scheduling import Need, Segment
from open_practice.patient_portal.accounts import PortalAccounts
from open_practice.patient_portal.facility_requests import FacilityRequests
from open_practice.patient_portal.roster import FacilityRoster, ServicePeriod
from open_practice.patient_portal.roster_series import RosterSeries, SeriesDemand, Supply
from open_practice.recurring_rounds import Pattern


class FacilityRequestsTests(TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "requests.sqlite"
        self.now = datetime(2027, 1, 11, 8, tzinfo=timezone.utc)
        self.store = PortalAccounts(clock=lambda: self.now)
        self.roster = FacilityRoster(clock=lambda: self.now)
        self.people = ("one", "two", "three")
        self.periods = [self.roster.admit(p, ServicePeriod("p", "org", "north", p, self.now)) for p in self.people]
        self.minutes = {"one": 15, "two": 30, "three": None}
        self.shift = self.login("day")
        self.queue = self.open_queue()

    def open_queue(self):
        return FacilityRequests(self.path, self.store, self.roster,
                                resolve=lambda p: Need(p.resident, "review", self.minutes[p.resident]))

    def login(self, actor, site="north", operations=("schedule", "roster")):
        session = self.store.sign_in(actor, verified=True)
        grant = self.store.add_login(actor, "p", "facility", "org", site=site,
                                     evidence="review-" + actor, operations=operations)
        return session, session.switch(grant.id)

    def test_two_shifts_share_demand_after_restart_no_provider_or_date(self):
        shifts = (self.shift, self.login("evening"))
        with ThreadPoolExecutor(2) as pool:
            results = list(pool.map(lambda shift: self.queue.submit(*shift, self.people), shifts))
        self.assertEqual(results[0], results[1])
        current = self.open_queue().current(*self.shift)
        self.assertEqual(current, results[0])
        self.assertEqual(len(current.requests), 3)
        self.assertEqual((current.known_minutes, current.unresolved), (45, 1))
        self.assertTrue(all(row.need.day is None and row.need.provider is None for row in current.requests))
        self.minutes["three"] = 25
        updated = self.queue.submit(*self.shift, ("three",))
        self.assertEqual((updated.known_minutes, updated.unresolved), (70, 0))
        self.assertEqual(updated.requests[-1].id, current.requests[-1].id)

    def test_duration_conflict_rolls_back_new_sibling(self):
        before = self.queue.submit(*self.shift, ("two",))
        self.minutes["two"] = 31
        with self.assertRaises(ValueError):
            self.queue.submit(*self.shift, self.people)
        self.assertEqual(self.queue.current(*self.shift), before)

    def test_discharge_and_return_do_not_reactivate_old_demand(self):
        before = self.queue.submit(*self.shift, ("one",))
        self.now += timedelta(hours=1)
        self.roster.discharge("leave", self.periods[0], at=self.now)
        self.roster.admit("again", ServicePeriod("p", "org", "north", "one", self.now))
        self.assertFalse(self.queue.current(*self.shift).requests)
        self.assertNotEqual(self.queue.submit(*self.shift, ("one",)), before)

    def test_denied_batch_and_mid_lookup_transfer(self):
        for shift in (self.login("west", "west"), self.login("limited", operations=("roster",))):
            with self.assertRaises(PermissionError):
                self.queue.submit(*shift, self.people)

        def transfer(period):
            if period.resident == "three":
                self.roster.transfer("move", self.periods[-1], "org", "west", at=self.now + timedelta(hours=1))
            return Need(period.resident, "check", 15)

        self.queue.resolve = transfer
        with self.assertRaises(PermissionError):
            self.queue.submit(*self.shift, self.people)
        self.assertFalse(self.queue.current(*self.shift).requests)

    def test_discharge_in_first_lookup_stops_before_reading_second_resident(self):
        seen = []

        def lookup(period):
            seen.append(period.resident)
            self.now += timedelta(hours=1)
            self.roster.discharge("leave", self.periods[1], at=self.now)
            return Need(period.resident, "review", 15)

        self.queue.resolve = lookup
        with self.assertRaises(PermissionError):
            self.queue.submit(*self.shift, self.people)
        self.assertEqual(seen, ["one"])
        self.assertEqual(self.queue.current(*self.shift).requests, ())

    def test_submission_order_survives_roster_order_and_discharge(self):
        self.queue.submit(*self.shift, self.people[::-1])
        self.now += timedelta(hours=1)
        self.roster.discharge("leave", self.periods[1], at=self.now)
        rows = self.open_queue().current(*self.shift).requests
        self.assertEqual([row.need.patient for row in rows], ["three", "one"])

    def test_existing_request_minutes_feed_recurring_preview(self):
        self.queue.submit(*self.shift, self.people)
        day = self.now.date()
        pattern = Pattern(day, (0,), count=1)

        def read(grant, periods):
            requests = self.queue.current(*self.shift).requests
            demand = tuple(SeriesDemand(period, row.need, pattern) for period, row in zip(periods, requests))
            return Supply(grant.practice, grant.subject, grant.site, "UTC", demand,
                          (Segment(day, "a", 45, confirmed=True, start=540),))

        series = RosterSeries(self.store, self.roster, read=read, eligible=lambda *_: True)
        result = series.preview(*self.shift, self.people)
        self.assertEqual([r.status for r in result], ["available", "available", "pending"])
        self.assertEqual([r.segment.start for r in result if r.segment], [540, 555])
        self.assertEqual(self.queue.current(*self.shift).known_minutes, 45)
