from dataclasses import replace
from datetime import datetime, timedelta, timezone
from unittest import TestCase

from open_practice.patient_portal.accounts import PortalAccounts
from open_practice.patient_portal.facility_calendar import CalendarVisit
from open_practice.patient_portal.roster import FacilityRoster, ServicePeriod
from open_practice.patient_portal.series_review import SeriesReview


class SeriesReviewTests(TestCase):
    def setUp(self):
        self.now = datetime(2027, 1, 4, 8, tzinfo=timezone.utc)
        self.day = timedelta(days=1)
        self.duration = timedelta(minutes=20)
        self.store = PortalAccounts(clock=lambda: self.now)
        self.roster = FacilityRoster(clock=lambda: self.now)
        self.period = self.roster.admit("admit", ServicePeriod("practice", "org", "A", "A1",
                                                              self.now - self.day))
        self.session = self.store.sign_in("coordinator", verified=True)
        self.grant = self.membership()
        self.selection = self.session.switch(self.grant.id)
        self.first = CalendarVisit("practice", "org", "A", "A1", self.period.start, "provider",
                                   self.now + self.day, self.now + self.day + self.duration)
        self.second = self.shift(self.first, self.day * 2)
        self.visits = (self.first, self.second)
        self.review = SeriesReview(self.store, self.roster, clock=lambda: self.now)

    @staticmethod
    def shift(visit, delta):
        return replace(visit, start=visit.start + delta, end=visit.end + delta)

    def membership(self, *, actor="coordinator", store=None, operations=("roster", "schedule"),
                   site="A", evidence="assignment", **kwargs):
        return (store or self.store).add_login(actor, "practice", "facility", "org", site=site,
                                               evidence=evidence, operations=operations, **kwargs)

    def prepare(self):
        return self.review.prepare(self.session, self.selection, self.visits)

    def resolve(self, token):
        return self.review.resolve(self.session, self.selection, token, self.visits)

    def test_current_review_is_bound_to_full_details_and_latest_refresh(self):
        ticket = self.prepare()
        self.assertEqual(self.resolve(ticket), self.visits)
        newer = self.prepare()
        self.assertNotEqual(ticket, newer)
        with self.assertRaises(PermissionError):
            self.resolve(ticket)
        with self.assertRaises(PermissionError):
            self.resolve("unknown")
        self.assertEqual(self.resolve(newer), self.visits)
        for changed in ((self.first,), self.visits[::-1],
                        (self.first, replace(self.second, provider="replacement")),
                        (self.first, self.shift(self.second, self.duration)),
                        (self.first, replace(self.second, end=self.second.end + self.duration))):
            prior = self.prepare()
            with self.assertRaises(PermissionError):
                self.review.resolve(self.session, self.selection, prior, changed)
            with self.assertRaises(PermissionError):
                self.resolve(prior)

    def test_one_or_many_available_dates_only_one_review_per_session(self):
        for count in range(1, 10):
            self.visits = tuple(self.shift(self.first, i * self.day) for i in range(count))
            token = self.prepare()
            self.assertEqual(self.resolve(token), self.visits)
        self.assertEqual(len(self.review._latest), 1)

    def test_unavailable_refresh_clears_prior_preview_and_rejects_malformed_series(self):
        self.roster.admit("admit-2", replace(self.period, resident="A2"))
        prior = self.prepare()
        for bad in ((), list(self.visits), ("not a visit",), (self.first, self.first),
                    (self.first, self.shift(self.first, self.duration)),
                    (self.first, replace(self.second, resident="A2")),
                    (replace(self.first, end=self.second.end), self.second)):
            with self.assertRaises(ValueError):
                self.review.prepare(self.session, self.selection, bad)
        with self.assertRaises(PermissionError):
            self.resolve(prior)

    def test_reject_entire_series_if_one_visit_is_out_of_scope(self):
        for changes in (dict(practice="other"), dict(organization="other"), dict(site="B"),
                        dict(service_start=self.period.start - self.day)):
            mixed = (self.first, replace(self.second, **changes))
            with self.subTest(changes=changes), self.assertRaises(PermissionError):
                self.review.prepare(self.session, self.selection, mixed)

    def test_grant_and_admission_must_cover_every_visit_through_end(self):
        for actor, end in (("exact", self.second.end), ("short", self.second.end - self.duration)):
            member = self.membership(actor=actor, expires_at=end)
            user = self.store.sign_in(actor, verified=True)
            selection = user.switch(member.id)
            if actor == "short":
                with self.assertRaises(PermissionError):
                    self.review.prepare(user, selection, self.visits)
            else:
                ticket = self.review.prepare(user, selection, self.visits)
                self.assertEqual(self.review.resolve(user, selection, ticket, self.visits), self.visits)
        self.roster.discharge("exact", self.period, at=self.second.end)
        token = self.prepare()
        self.assertEqual(self.resolve(token), self.visits)
        self.visits += (self.shift(self.second, self.day),)
        with self.assertRaises(PermissionError):
            self.prepare()

    def test_first_visit_starts_during_calendar_read(self):
        token = self.prepare()

        def advance():
            self.now = self.first.start + timedelta(seconds=1)
            return self.now

        self.roster._clock = advance
        self.now = self.first.start
        with self.assertRaises(PermissionError):
            self.resolve(token)
        self.now = self.first.start
        with self.assertRaises(PermissionError):
            self.prepare()

    def test_recheck_when_start_passes_or_earlier_discharge_is_recorded(self):
        token = self.prepare()
        self.now = self.first.start
        self.assertEqual(self.resolve(token), self.visits)
        self.now += timedelta(seconds=1)
        with self.assertRaises(PermissionError):
            self.resolve(token)
        self.visits = (self.second,)
        token = self.prepare()
        self.roster.discharge("early", self.period, at=self.second.end - timedelta(seconds=1))
        with self.assertRaises(PermissionError):
            self.resolve(token)

    def test_transfer_and_readmission_require_fresh_admission_and_review(self):
        prior = self.prepare()
        away = self.roster.transfer("move", self.period, "org", "B", at=self.now)
        self.now += self.duration
        back = self.roster.transfer("return", away, "org", "A", at=self.now)
        with self.assertRaises(PermissionError):
            self.resolve(prior)
        with self.assertRaises(PermissionError):
            self.prepare()
        self.visits = tuple(replace(v, service_start=back.start) for v in self.visits)
        self.assertEqual(self.resolve(self.prepare()), self.visits)

    def test_no_cross_session_use_context_switch_withdrawal_or_reissue(self):
        token = self.prepare()
        other = self.store.sign_in("coordinator", verified=True)
        selection = other.switch(self.grant.id)
        with self.assertRaises(PermissionError):
            self.review.resolve(other, selection, token, self.visits)
        self.session.switch(self.membership(site="B").id)
        with self.assertRaises(PermissionError):
            self.resolve(token)
        self.selection = self.session.switch(self.grant.id)
        with self.assertRaises(PermissionError):
            self.resolve(token)
        prior = self.prepare()
        self.store.revoke(self.grant.id)
        with self.assertRaises(PermissionError):
            self.resolve(prior)
        new = self.membership(evidence="new-assignment")
        self.selection = self.session.switch(new.id)
        with self.assertRaises(PermissionError):
            self.resolve(prior)
        ticket = self.prepare()
        self.session.logout()
        with self.assertRaises(PermissionError):
            self.resolve(ticket)

    def test_only_own_store_with_both_permissions(self):
        with self.assertRaises(PermissionError):
            self.review.prepare(None, self.selection, self.visits)
        ticket = self.prepare()
        with self.assertRaises(PermissionError):
            self.review.resolve(None, self.selection, ticket, self.visits)
        with self.assertRaises(PermissionError):
            self.resolve(None)
        foreign = PortalAccounts(clock=lambda: self.now)
        for store, rights in ((foreign, ("roster", "schedule")), (self.store, ("roster",)),
                              (self.store, ("schedule",)), (self.store, ("finance",))):
            member = self.membership(store=store, actor=rights[0], operations=rights)
            user = store.sign_in(rights[0], verified=True)
            selection = user.switch(member.id)
            with self.assertRaises(PermissionError):
                self.review.prepare(user, selection, self.visits)

    def test_late_prepare_or_resolve_cannot_overwrite_newer_review(self):
        latest = []

        def refresh():
            if not latest:
                latest.append(None)
                latest[0] = self.prepare()
            return self.now

        self.review = SeriesReview(self.store, self.roster, clock=refresh)
        with self.assertRaises(PermissionError):
            self.prepare()
        first = latest.pop()
        with self.assertRaises(PermissionError):
            self.resolve(first)
        self.assertEqual(self.resolve(latest[0]), self.visits)
