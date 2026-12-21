from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from unittest import TestCase

from open_practice.group_scheduling import Need, Segment
from open_practice.patient_portal.accounts import PortalAccounts
from open_practice.patient_portal.facility_requests import DraftConflict, FacilityRequests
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

    def save(self, residents):
        return self.queue.save_draft(*self.shift, residents, revision=self.queue.draft(*self.shift).revision)

    def test_draft_crosses_shifts_and_restart_but_only_submission_creates_demand(self):
        before = self.save(self.people[::-1])
        evening = self.login("evening")
        queue = self.open_queue()
        self.assertEqual(queue.draft(*evening), before)
        self.assertEqual(queue.current(*evening).requests, ())
        result = queue.submit_draft(*evening, revision=before.revision)
        self.assertEqual([row.need.patient for row in result.requests], list(self.people[::-1]))
        self.assertEqual((result.known_minutes, result.unresolved), (45, 1))
        self.assertFalse(self.queue.draft(*self.shift).residents)
        after = self.save(("two",))
        queue.resolve = lambda _: self.fail("Do not resolve a submitted revision twice")
        self.assertEqual(queue.submit_draft(*evening, revision=before.revision), result)
        self.assertEqual(queue.draft(*evening), after)

    def test_retries_release_database_before_reading_the_current_queue(self):
        saved = self.save(("one",))
        evening = self.login("evening")
        other = self.open_queue()
        read = self.queue.current

        def current(session, selection):
            # Simulate a writer arriving precisely before the reply is read.
            with closing(sqlite3.connect(self.path, timeout=0)) as db, db:
                db.execute("BEGIN EXCLUSIVE")
            self.save(("two",))
            return read(session, selection)

        def race(period):
            other.submit_draft(*evening, revision=saved.revision)
            return Need(period.resident, "review", 15)

        self.queue.resolve = race
        self.queue.current = current
        for _ in range(2):
            result = self.queue.submit_draft(*evening, revision=saved.revision)
            self.assertEqual(result.known_minutes, 15)
            self.assertEqual(other.draft(*self.shift).residents, ("two",))

    def test_simultaneous_save_returns_winning_selection_to_other_editor(self):
        revision = self.queue.draft(*self.shift).revision
        evening = self.login("evening")

        def save(shift, ref):
            try:
                return True, self.queue.save_draft(*shift, (ref,), revision=revision)
            except DraftConflict as conflict:
                return False, conflict.current

        with ThreadPoolExecutor(2) as pool:
            results = list(pool.map(save, (self.shift, evening), ("one", "two")))
        self.assertEqual(sum(won for won, _ in results), 1)
        self.assertEqual(results[0][1], results[1][1])
        self.assertEqual(self.queue.current(*evening).requests, ())

    def test_old_draft_is_not_submitted_for_a_new_admission(self):
        before = self.save(("one", "two"))
        self.now += timedelta(hours=1)
        self.roster.discharge("leave", self.periods[0], at=self.now)
        self.roster.admit("again", ServicePeriod("p", "org", "north", "one", self.now))
        with self.assertRaises(DraftConflict) as error:
            self.queue.submit_draft(*self.shift, revision=before.revision)
        current = error.exception.current
        self.assertEqual(current.residents, ("two",))
        self.assertTrue(current.needs_review)
        with self.assertRaises(DraftConflict):
            self.queue.submit_draft(*self.shift, revision=current.revision)
        with self.assertRaises(DraftConflict):
            self.queue.save_draft(*self.shift, ("one",), revision=before.revision)
        new = self.save(current.residents)
        self.assertFalse(new.needs_review)
        result = self.queue.submit_draft(*self.shift, revision=new.revision)
        self.assertEqual([row.need.patient for row in result.requests], ["two"])

    def test_draft_access_checks_and_different_site(self):
        before = self.save(("one",))
        west = self.login("west", "west")
        self.assertEqual(self.queue.draft(*west).residents, ())
        with self.assertRaises(DraftConflict) as error:
            self.queue.submit_draft(*west, revision=before.revision)
        self.assertFalse(error.exception.current.residents)
        with self.assertRaises(PermissionError):
            self.queue.draft(*self.login("roster", operations=("roster",)))
        with self.assertRaises(PermissionError):
            self.save(("outside",))
        self.shift[0].logout()
        with self.assertRaises(PermissionError):
            self.queue.submit_draft(*self.shift, revision=before.revision)

    def test_edit_during_resolution_preserves_new_draft_and_creates_no_requests(self):
        before = self.save(("one",))
        other = self.login("other")

        def resolve(period):
            self.queue.save_draft(*other, ("two",), revision=before.revision)
            return Need(period.resident, "review", 15)

        self.queue.resolve = resolve
        with self.assertRaises(DraftConflict) as error:
            self.queue.submit_draft(*self.shift, revision=before.revision)
        self.assertEqual(error.exception.current.residents, ("two",))
        self.assertEqual(self.queue.current(*self.shift).requests, ())

    def test_failed_submission_keeps_selection_and_can_retry(self):
        self.queue.submit(*self.shift, ("two",))
        saved = self.save(("one", "two"))
        self.minutes["two"] = 32
        with self.assertRaises(ValueError):
            self.queue.submit_draft(*self.shift, revision=saved.revision)
        self.assertEqual(self.queue.draft(*self.shift), saved)
        self.assertEqual(self.queue.current(*self.shift).known_minutes, 30)
        self.minutes["two"] = 30
        result = self.queue.submit_draft(*self.shift, revision=saved.revision)
        self.assertEqual(result.known_minutes, 45)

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
