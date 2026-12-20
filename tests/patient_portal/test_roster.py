from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from unittest import TestCase

from open_practice.patient_portal.accounts import PortalAccounts
from open_practice.patient_portal.roster import FacilityRoster, ServicePeriod


class RosterTests(TestCase):
    def setUp(self):
        self.now = datetime(2027, 1, 11, 9, tzinfo=timezone.utc)
        self.later = self.now + timedelta(hours=1)
        self.store = PortalAccounts(clock=lambda: self.now)
        self.roster = FacilityRoster(clock=lambda: self.now)
        self.session = self.store.sign_in("coordinator", verified=True)
        self.east = self.membership("east")
        self.west = self.membership("west", org="other")
        self.selection = self.session.switch(self.east.id)
        self.period = self.roster.admit(
            "admit", ServicePeriod("practice", "org", "east", "r1", self.now)
        )

    def membership(self, site, org="org", practice="practice", **kwargs):
        return self.store.add_login(
            "coordinator", practice, "facility", org, site=site, evidence="review-" + site,
            operations={"roster"}, **kwargs
        )

    def test_transfer_cuts_off_open_read_and_preserves_other_practice(self):
        other = self.roster.admit("admit", ServicePeriod("p2", "org", "east", "r1", self.now))
        self.roster.admit("extra", ServicePeriod("p2", "org", "east", "r2", self.now))
        self.roster.admit("other-org", ServicePeriod("practice", "other", "east", "r3", self.now))
        destination = self.roster.transfer("move", self.period, "other", "west", at=self.later)
        self.assertEqual(self.roster.residents(self.session, self.selection), ("r1",))
        with self.assertRaises(PermissionError):
            self.roster.require_resident(self.session, self.selection, "r1", self.later)
        self.now = self.later
        self.assertEqual(self.roster.residents(self.session, self.selection), ())
        with self.assertRaises(PermissionError):
            self.roster.require_resident(self.session, self.selection, "r1", self.period.start)
        current = self.session.switch(self.west.id)
        self.assertEqual(self.roster.require_resident(self.session, current, "r1", self.now),
                         destination)
        with self.assertRaises(PermissionError):
            self.roster.require_resident(self.session, current, "r1", self.period.start)
        second = self.session.switch(self.membership("east", practice="p2").id)
        self.assertEqual(self.roster.residents(self.session, second), ("r1", "r2"))
        self.assertEqual(self.roster.require_resident(self.session, second, "r1"), other)

    def test_discharge_and_readmission_do_not_restore_old_history(self):
        closed = self.roster.discharge("end", self.period, at=self.later)
        self.now = self.later
        self.assertFalse(self.roster.serves("practice", "org", "east", "r1"))
        again = ServicePeriod("practice", "org", "east", "r1", self.now)
        self.roster.admit("return", again)
        self.assertEqual(self.roster.discharge("end", self.period, at=self.later), closed)
        self.assertTrue(self.roster.serves("practice", "org", "east", "r1"))
        with self.assertRaises(PermissionError):
            self.roster.require_resident(self.session, self.selection, "r1", self.period.start)

    def test_discharge_without_an_instant_does_not_consume_the_event(self):
        with self.assertRaises(ValueError):
            self.roster.discharge("leave", self.period, at=None)
        closed = self.roster.discharge("leave", self.period, at=self.later)
        self.assertEqual(closed.end, self.later)

    def test_old_selection_expiry_and_revocation_deny_direct_and_list_reads(self):
        def denied(selection):
            with self.assertRaises(PermissionError):
                self.roster.residents(self.session, selection)
            with self.assertRaises(PermissionError):
                self.roster.require_resident(self.session, selection, "r1")

        current = self.session.switch(self.east.id)
        denied(self.selection)
        self.store.revoke(self.east.id)
        denied(current)
        temporary = self.session.switch(self.membership("south", expires_at=self.later).id)
        self.now = self.later
        denied(temporary)
        finance = self.store.add_login(
            "coordinator", "practice", "facility", "org", site="east",
            evidence="finance-only", operations={"finance"}
        )
        denied(self.session.switch(finance.id))

    def test_retries_conflicts_and_stale_commands_cannot_rewrite_history(self):
        move = self.roster.transfer
        dest = move("move", self.period, "other", "west", at=self.later)
        self.roster.admit("admit", self.period)
        self.assertEqual(move("move", self.period, "other", "west", at=self.later), dest)
        with self.assertRaises(ValueError):
            move("move", self.period, "org", "south", at=self.later)
        with self.assertRaises(ValueError):
            self.roster.discharge("stale", self.period, at=self.later)
        with self.assertRaises(ValueError):
            self.roster.admit("overlap", ServicePeriod("practice", "org", "south", "r1", self.now))
        self.now = self.later
        self.assertTrue(self.roster.serves("practice", "other", "west", "r1"))

    def test_finite_service_window_and_invalid_boundaries(self):
        end = self.later + timedelta(hours=1)
        closed = self.roster.discharge("end", self.period, at=end)
        for when in (self.now, end, self.later.replace(tzinfo=None)):
            with self.assertRaises(ValueError):
                self.roster.transfer("move", closed, "other", "west", at=when)
        dest = self.roster.transfer("move", closed, "other", "west", at=self.later)
        self.assertEqual(dest.end, end)
        self.now = end
        self.assertFalse(self.roster.serves("practice", "other", "west", "r1"))

    def test_competing_transfers_cannot_split_service(self):
        def attempt(site):
            try:
                self.roster.transfer(site, self.period, "org", site, at=self.later)
                return True
            except ValueError:
                return False

        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertCountEqual(pool.map(attempt, ("west", "south")), [True, False])
        self.now = self.later
        self.assertEqual(sum(self.roster.serves("practice", "org", site, "r1")
                             for site in ("west", "south")), 1)
