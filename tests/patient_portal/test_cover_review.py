from dataclasses import replace
from datetime import datetime, timedelta, timezone
from unittest import TestCase

from open_practice.patient_portal.accounts import PortalAccounts
from open_practice.patient_portal.cover_review import CoverReview
from open_practice.patient_portal.facility_calendar import CalendarVisit
from open_practice.patient_portal.roster import FacilityRoster, ServicePeriod


class CoverReviewTests(TestCase):
    def setUp(self):
        self.now = datetime(2027, 1, 4, 8, tzinfo=timezone.utc)
        self.duration = timedelta(minutes=20)
        self.store = PortalAccounts(clock=lambda: self.now)
        self.roster = FacilityRoster(clock=lambda: self.now)
        self.session = self.store.sign_in("coordinator", verified=True)
        self.member = self.membership()
        self.selection = self.session.switch(self.member.id)
        admitted = self.now - timedelta(days=1)
        self.period = self.roster.admit("first", ServicePeriod("practice", "org", "A", "A1", admitted))
        self.other = self.roster.admit("second", replace(self.period, resident="A2"))
        start = self.now + timedelta(hours=1)
        self.first = CalendarVisit("practice", "org", "A", "A1", admitted, "cover", start,
                                   start + self.duration)
        self.second = replace(self.first, resident="A2", start=self.first.end,
                              end=self.first.end + self.duration)
        self.visits = (self.first, self.second)
        self.review = CoverReview(self.store, self.roster, clock=lambda: self.now)

    def membership(self, *, actor="coordinator", store=None, operations=("roster", "schedule"),
                   site="A", evidence="membership", **kwargs):
        return (store or self.store).add_login(actor, "practice", "facility", "org", site=site,
                                               evidence=evidence, operations=operations, **kwargs)

    def prepare(self):
        return self.review.prepare(self.session, self.selection, "proposal", self.visits)

    def resolve(self, token):
        return self.review.resolve(self.session, self.selection, token, "proposal", self.visits)

    def test_one_or_more_adjacent_visits_and_only_one_current_preview(self):
        older = self.prepare()
        self.assertEqual(self.resolve(older), self.visits)
        self.visits = (self.first,)
        current = self.prepare()
        self.assertNotEqual(current, older)
        self.assertNotEqual(current, "proposal")
        with self.assertRaises(PermissionError):
            self.resolve(older)
        self.assertEqual(self.resolve(current), self.visits)
        self.assertEqual(len(self.review._latest), 1)

    def test_identical_visits_under_replacement_proposal_cannot_reuse_reference(self):
        token = self.prepare()
        with self.assertRaises(PermissionError):
            self.review.resolve(self.session, self.selection, token, "different", self.visits)
        with self.assertRaises(PermissionError):
            self.resolve(token)
        with self.assertRaises(ValueError):
            self.review.prepare(self.session, self.selection, "", self.visits)

    def test_removal_substitution_or_time_change_invalidates_whole_day(self):
        for visits in ((self.first,), tuple(replace(v, provider="different") for v in self.visits),
                       (self.first, replace(self.second, end=self.second.end + self.duration))):
            token = self.prepare()
            with self.assertRaises(PermissionError):
                self.review.resolve(self.session, self.selection, token, "proposal", visits)
            with self.assertRaises(PermissionError):
                self.resolve(token)

    def test_malformed_unordered_mixed_provider_and_cross_date_inputs(self):
        tomorrow = timedelta(days=1)
        overnight = replace(self.second, end=self.second.end + tomorrow)
        next_day = replace(overnight, start=self.second.start + tomorrow)
        overlapping = replace(self.second, start=self.first.start)
        prior = self.prepare()
        for rows in ((), list(self.visits), ("unexpected",), self.visits[::-1],
                     (self.first, replace(self.second, provider="other")),
                     (self.first, overlapping), (self.first, next_day), (overnight,)):
            with self.subTest(rows=rows), self.assertRaises(ValueError):
                self.review.prepare(self.session, self.selection, "proposal", rows)
        with self.assertRaises(PermissionError):
            self.resolve(prior)

    def test_distinct_visits_for_one_resident_may_end_at_midnight(self):
        midnight = (self.now + timedelta(days=1)).replace(hour=0)
        late = replace(self.first, start=midnight - timedelta(minutes=15), end=midnight)
        self.visits = (self.first, late)
        token = self.prepare()
        self.assertEqual(self.resolve(token), self.visits)
        self.visits = (replace(late, end=midnight + timedelta(minutes=1)),)
        with self.assertRaises(ValueError):
            self.prepare()

    def test_one_ineligible_resident_blocks_whole_day(self):
        for changes in (dict(practice="south"), dict(organization="other"), dict(site="B"),
                        dict(resident="unserved"), dict(service_start=self.now)):
            self.visits = (self.first, replace(self.second, **changes))
            with self.subTest(changes=changes), self.assertRaises(PermissionError):
                self.prepare()

    def test_complete_day_must_fit_membership_and_each_admission(self):
        for actor, end in (("through", self.second.end), ("short", self.first.end)):
            grant = self.membership(actor=actor, expires_at=end)
            user = self.store.sign_in(actor, verified=True)
            selection = user.switch(grant.id)
            if actor == "short":
                with self.assertRaises(PermissionError):
                    self.review.prepare(user, selection, "proposal", self.visits)
            else:
                token = self.review.prepare(user, selection, "proposal", self.visits)
                self.assertEqual(self.review.resolve(user, selection, token, "proposal", self.visits),
                                 self.visits)
        token = self.prepare()
        self.roster.discharge("early", self.other, at=self.second.end - timedelta(seconds=1))
        with self.assertRaises(PermissionError):
            self.resolve(token)

    def test_same_site_readmission_cannot_reuse_previous_proposal(self):
        token = self.prepare()
        moved = self.roster.transfer("move", self.other, "org", "B", at=self.now)
        self.now += self.duration
        self.roster.transfer("return", moved, "org", "A", at=self.now)
        with self.assertRaises(PermissionError):
            self.resolve(token)
        with self.assertRaises(PermissionError):
            self.prepare()

    def test_foreign_store_and_missing_roles_are_denied(self):
        for store, rights in ((PortalAccounts(clock=lambda: self.now), ("roster", "schedule")),
                              (self.store, ("roster",)), (self.store, ("schedule",))):
            user = store.sign_in(rights[0], verified=True)
            grant = self.membership(actor=rights[0], store=store, operations=rights)
            selection = user.switch(grant.id)
            with self.assertRaises(PermissionError):
                self.review.prepare(user, selection, "proposal", self.visits)

    def test_current_session_selection_revocation_and_reissue(self):
        token = self.prepare()
        other = self.store.sign_in("coordinator", verified=True)
        selection = other.switch(self.member.id)
        with self.assertRaises(PermissionError):
            self.review.resolve(other, selection, token, "proposal", self.visits)
        self.session.switch(self.membership(site="B").id)
        self.selection = self.session.switch(self.member.id)
        with self.assertRaises(PermissionError):
            self.resolve(token)
        token = self.prepare()
        self.store.revoke(self.member.id)
        with self.assertRaises(PermissionError):
            self.resolve(token)
        self.selection = self.session.switch(self.membership(evidence="new").id)
        with self.assertRaises(PermissionError):
            self.resolve(token)
        current = self.prepare()
        self.session.logout()
        with self.assertRaises(PermissionError):
            self.resolve(current)

    def test_first_visit_starts_during_read(self):
        token = self.prepare()
        self.now = self.first.start
        self.assertEqual(self.resolve(token), self.visits)

        def advance():
            self.now += timedelta(seconds=1)
            return self.now

        self.roster._clock = advance
        with self.assertRaises(PermissionError):
            self.resolve(token)

    def test_slow_prepare_and_resolve_cannot_overwrite_a_newer_review(self):
        latest = []

        def refresh():
            if not latest:
                latest.append(None)
                latest[0] = self.prepare()
            return self.now

        self.review = CoverReview(self.store, self.roster, clock=refresh)
        with self.assertRaises(PermissionError):
            self.prepare()
        older = latest.pop()
        with self.assertRaises(PermissionError):
            self.resolve(older)
        self.assertEqual(self.resolve(latest[0]), self.visits)
