from dataclasses import FrozenInstanceError, fields, replace
from datetime import datetime, timedelta, timezone
from unittest import TestCase

from open_practice.patient_portal.accounts import PortalAccounts
from open_practice.patient_portal.facility_calendar import CalendarVisit
from open_practice.patient_portal.facility_offers import FacilityOffers
from open_practice.patient_portal.roster import FacilityRoster, ServicePeriod

FIRST = "internal-1"
SECOND = "internal-2"


class FacilityOfferTests(TestCase):
    def setUp(self):
        self.now = datetime(2027, 1, 11, 9, tzinfo=timezone.utc)
        self.hour = timedelta(hours=1)
        self.store = PortalAccounts(clock=lambda: self.now)
        self.roster = FacilityRoster(clock=lambda: self.now)
        self.session = self.store.sign_in("coordinator", verified=True)
        self.grant = self.membership(expires_at=self.now + 2 * self.hour)
        self.selection = self.session.switch(self.grant.id)
        self.period = self.roster.admit("admit", ServicePeriod("north", "org", "east", "r1",
                                                              self.now - self.hour))
        self.visit = CalendarVisit("north", "org", "east", "r1", self.period.start, "provider",
                                   self.now + self.hour, self.now + 2 * self.hour)
        self.rows = {FIRST: self.visit}
        self.reads = 0
        self.during_read = lambda: None
        self.offers = FacilityOffers(self.store, self.roster, self.read, clock=lambda: self.now)

    def membership(self, *, actor="coordinator", store=None, site="east", evidence="proof",
                   operations=("roster", "schedule"), **kwargs):
        return (store or self.store).add_login(actor, "north", "facility", "org", site=site,
                                               evidence=evidence, operations=operations, **kwargs)

    def read(self):
        self.reads += 1
        result = self.rows.copy()
        self.during_read()
        return result

    def listings(self):
        return self.offers.listings(self.session, self.selection)

    def resolve(self, token):
        return self.offers.resolve(self.session, self.selection, token)

    def test_projection_is_scoped_sorted_immutable_and_does_not_grant_export_or_payment(self):
        self.roster.admit("south", replace(self.period, practice="south"))
        self.roster.admit("west", replace(self.period, site="west", resident="r2"))
        self.roster.admit("other", replace(self.period, organization="other", resident="r3"))
        earlier = replace(self.visit, start=self.now, end=self.visit.start)
        self.rows.update({SECOND: earlier,
                          "other-practice": replace(self.visit, practice="south"),
                          "other-site": replace(self.visit, site="west", resident="r2"),
                          "other-org": replace(self.visit, organization="other", resident="r3"),
                          "unrelated": replace(self.visit, resident="missing"),
                          "old": replace(self.visit, service_start=self.period.start - self.hour)})
        first, second = self.listings()
        self.assertEqual((first.visit, second.visit), (earlier, self.visit))
        self.assertEqual({f.name for f in fields(first)}, {"visit", "token"})
        with self.assertRaises(FrozenInstanceError):
            first.token = "changed"
        self.assertNotIn("internal", repr(first))
        self.assertEqual(self.resolve(first.token), SECOND)
        self.assertEqual(self.resolve(second.token), FIRST)
        for operation in ("finance", "export", "pay"):
            with self.assertRaises(PermissionError):
                self.session.require(self.selection, operation)

    def test_only_owning_store_and_both_permissions_can_load_the_reader(self):
        foreign = PortalAccounts(clock=lambda: self.now)
        for store, role in ((foreign, ("roster", "schedule")), (self.store, ("roster",)),
                            (self.store, ("schedule",)), (self.store, ("finance",))):
            actor = role[0] + str(len(role))
            grant = self.membership(store=store, actor=actor, operations=role)
            user = store.sign_in(actor, verified=True)
            selection = user.switch(grant.id)
            with self.assertRaises(PermissionError):
                self.offers.listings(user, selection)
        self.assertEqual(self.reads, 0)

    def test_identical_public_visits_remain_separate_and_refresh_is_bounded(self):
        self.rows[SECOND] = self.visit
        a, b = self.listings()
        self.assertNotEqual(a.token, b.token)
        self.rows = dict(reversed(list(self.rows.items())))
        for _ in range(15):
            self.assertEqual(self.listings(), (a, b))
        self.assertEqual(len(self.offers._tokens[self.session]), 2)
        resolved = {self.resolve(a.token), self.resolve(b.token)}
        self.assertSetEqual(resolved, {FIRST, SECOND})
        removed = self.resolve(a.token)
        del self.rows[removed]
        with self.assertRaises(PermissionError):
            self.resolve(a.token)
        self.assertEqual(self.listings(), (b,))
        self.assertEqual(len(self.offers._tokens[self.session]), 1)

    def test_changed_or_replaced_offer_never_retargets_a_token(self):
        listing, = self.listings()
        self.rows[FIRST] = replace(self.visit, provider="substitute")
        with self.assertRaises(PermissionError):
            self.resolve(listing.token)
        self.rows[FIRST] = self.visit
        replacement, = self.listings()
        self.assertNotEqual(listing.token, replacement.token)
        self.rows = {"new-ref": self.visit}
        with self.assertRaises(PermissionError):
            self.resolve(replacement.token)
        with self.assertRaises(PermissionError):
            self.resolve("new-ref")

    def test_unrelated_offer_change_preserves_token_but_changed_time_requires_review(self):
        listing, = self.listings()
        self.rows["other"] = replace(self.visit, provider="another")
        self.assertEqual(self.resolve(listing.token), FIRST)
        self.rows[FIRST] = replace(self.visit, start=self.now)
        with self.assertRaises(PermissionError):
            self.resolve(listing.token)

    def test_reject_malformed_reader_before_creating_tokens(self):
        for source in ((self.visit,), {"": self.visit}, {"bad": {"payment": 100}}):
            offers = FacilityOffers(self.store, self.roster, lambda: source, clock=lambda: self.now)
            with self.assertRaises(ValueError):
                offers.listings(self.session, self.selection)

    def test_other_session_and_switch_away_and_back_invalidate_selection(self):
        listing, = self.listings()
        for actor, grant in (("coordinator", self.grant), ("other", self.membership(actor="other"))):
            user = self.store.sign_in(actor, verified=True)
            selection = user.switch(grant.id)
            with self.assertRaises(PermissionError):
                self.offers.resolve(user, selection, listing.token)
        self.session.switch(self.membership(site="west").id)
        with self.assertRaises(PermissionError):
            self.resolve(listing.token)
        self.selection = self.session.switch(self.grant.id)
        with self.assertRaises(PermissionError):
            self.resolve(listing.token)
        fresh, = self.listings()
        self.assertNotEqual(fresh.token, listing.token)
        self.session.logout()
        with self.assertRaises(PermissionError):
            self.resolve(fresh.token)

    def test_future_visit_must_fit_entire_grant_and_active_service_period(self):
        self.rows["over"] = replace(self.visit, end=self.visit.end + timedelta(seconds=1))
        self.rows["past"] = replace(self.visit, start=self.period.start, end=self.now)
        listing, = self.listings()
        self.assertEqual(listing.visit.end, self.grant.expires_at)
        self.roster.discharge("close", self.period, at=self.visit.end - timedelta(seconds=1))
        with self.assertRaises(PermissionError):
            self.resolve(listing.token)
        self.assertEqual(self.listings(), ())

    def test_transfer_during_read_and_reentry_never_retain_an_old_offer(self):
        listing, = self.listings()

        def move():
            self.roster.transfer("transfer", self.period, "org", "west", at=self.now)

        self.during_read = move
        with self.assertRaises(PermissionError):
            self.resolve(listing.token)
        self.during_read = lambda: None
        west = self.roster.active_period("north", "org", "west", "r1")
        self.now = self.visit.start
        self.roster.transfer("return", west, "org", "east", at=self.now)
        self.assertEqual(self.listings(), ())
        self.rows[FIRST] = replace(self.visit, service_start=self.now)
        new, = self.listings()
        self.assertNotEqual(new.token, listing.token)
        self.assertEqual(self.resolve(new.token), FIRST)

    def test_revoke_during_lookup_and_reissue_deny_existing_token(self):
        listing, = self.listings()
        self.during_read = lambda: self.store.revoke(self.grant.id)
        with self.assertRaises(PermissionError):
            self.resolve(listing.token)
        self.during_read = lambda: None
        self.selection = self.session.switch(self.membership(evidence="new").id)
        with self.assertRaises(PermissionError):
            self.resolve(listing.token)
        self.assertNotEqual(self.listings()[0].token, listing.token)

    def test_older_refresh_cannot_overwrite_newer_listing(self):
        latest = []

        def finish_newer_refresh():
            self.during_read = lambda: None
            self.rows[FIRST] = replace(self.visit, provider="updated")
            latest.extend(self.listings())

        self.during_read = finish_newer_refresh
        with self.assertRaises(PermissionError):
            self.listings()
        listing, = latest
        self.assertEqual(listing.visit.provider, "updated")
        self.assertEqual(self.resolve(listing.token), FIRST)

    def test_start_passes_during_lookup(self):
        listing, = self.listings()
        self.during_read = lambda: setattr(self, "now", self.visit.start + timedelta(seconds=1))
        with self.assertRaises(PermissionError):
            self.resolve(listing.token)
        self.assertEqual(self.listings(), ())
