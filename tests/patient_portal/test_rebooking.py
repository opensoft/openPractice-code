from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from threading import Barrier
from unittest import TestCase

from open_practice.patient_portal.accounts import PortalAccounts
from open_practice.patient_portal.facility_calendar import CalendarVisit
from open_practice.patient_portal.rebooking import RebookingReview
from open_practice.patient_portal.roster import FacilityRoster, ServicePeriod
from open_practice.patient_portal.visit_readiness import VisitReadiness


class RebookingReviewTests(TestCase):
    def setUp(self):
        self.now = datetime(2027, 1, 4, 11, tzinfo=timezone.utc)
        self.day = timedelta(days=1)
        self.store = PortalAccounts(clock=lambda: self.now)
        self.roster = FacilityRoster(clock=lambda: self.now)
        self.period = self.roster.admit("admit", ServicePeriod("practice", "org", "A", "A1",
                                                              self.now - self.day))
        self.user, self.selection, self.grant = self.login("coordinator")
        self.original = CalendarVisit("practice", "org", "A", "A1", self.period.start, "original",
                                      self.now - timedelta(minutes=20), self.now)
        self.candidate = replace(self.original, provider="cover", start=self.original.start + self.day,
                                 end=self.original.end + self.day)
        self.rows = [self.original]
        self.stage = "queued"
        self.during_progress = lambda: None
        self.readiness = VisitReadiness(self.store, self.roster, lambda: self.rows, progress=self.progress)
        self.review = RebookingReview(self.store, self.roster, self.readiness)

    def login(self, actor, operations=("roster", "schedule", "coordinate"), **kwargs):
        grant = self.store.add_login(actor, "practice", "facility", "org", site="A",
                                     evidence="proof", operations=operations, **kwargs)
        user = self.store.sign_in(actor, verified=True)
        return user, user.switch(grant.id), grant

    def progress(self, visit):
        self.during_progress()
        return self.stage

    def prepare(self):
        return self.review.prepare(self.user, self.selection, self.original, self.candidate)

    def take(self, token):
        return self.review.take(self.user, self.selection, token)

    def test_single_use_pair_can_change_provider_and_never_changes_calendar(self):
        token = self.prepare()
        self.assertNotIn(self.original.provider, token)
        self.assertEqual(self.take(token), (self.original, self.candidate))
        with self.assertRaises(PermissionError):
            self.take(token)
        self.assertEqual(self.rows, [self.original])
        self.assertEqual(self.readiness.outcomes(self.user, self.selection), {self.original: "queued"})

    def test_only_queued_is_reviewable_and_failing_take_is_final(self):
        for stage in ("waiting", "skipped", "in_contact", "seen", "wrapped", "rebooked", "held"):
            self.stage = stage
            with self.subTest(stage=stage), self.assertRaises(PermissionError):
                self.prepare()
            self.stage = "queued"
            token = self.prepare()
            self.stage = stage
            with self.subTest(stage=stage), self.assertRaises(PermissionError):
                self.take(token)
            self.stage = "queued"
            with self.assertRaises(PermissionError):
                self.take(token)

    def test_same_admission_later_day_and_full_duration_are_required(self):
        for changed in (dict(practice="other"), dict(organization="elsewhere"), dict(site="B"),
                        dict(resident="A2"), dict(service_start=self.now)):
            candidate = replace(self.candidate, **changed)
            with self.subTest(changed=changed), self.assertRaises(PermissionError):
                self.review.prepare(self.user, self.selection, self.original, candidate)
        minute = timedelta(minutes=1)
        for invalid in (None, self.original, replace(self.original, start=self.now,
                                                     end=self.now + 20 * minute),
                        replace(self.candidate, end=self.candidate.end + minute),
                        replace(self.candidate, end=self.candidate.end - minute)):
            with self.subTest(candidate=invalid), self.assertRaises(ValueError):
                self.review.prepare(self.user, self.selection, self.original, invalid)

    def test_candidate_must_fit_authority_and_service_through_its_last_minute(self):
        end = self.candidate.end
        exact, selected, _ = self.login("through", expires_at=end)
        limited, other, _ = self.login("short", expires_at=end - timedelta(seconds=1))
        with self.assertRaises(PermissionError):
            self.review.prepare(limited, other, self.original, self.candidate)
        token = self.review.prepare(exact, selected, self.original, self.candidate)
        self.roster.discharge("discharge", self.period, at=end)
        self.assertEqual(self.review.take(exact, selected, token), (self.original, self.candidate))
        self.candidate = replace(self.candidate, start=self.candidate.start + self.day, end=end + self.day)
        with self.assertRaises(PermissionError):
            self.prepare()

    def test_original_change_and_withdrawal_during_progress_reject_candidate(self):
        token = self.prepare()
        self.during_progress = lambda: self.rows.clear()
        with self.assertRaises(PermissionError):
            self.take(token)
        self.during_progress = lambda: None
        self.rows[:] = [self.original]
        token = self.prepare()
        self.during_progress = lambda: self.store.revoke(self.grant.id)
        with self.assertRaises(PermissionError):
            self.take(token)

    def test_future_transfer_during_progress_removes_only_candidate_authority(self):
        token = self.prepare()
        self.during_progress = lambda: self.roster.transfer(
            "move", self.period, "org", "B", at=self.candidate.start)
        with self.assertRaises(PermissionError):
            self.take(token)
        self.assertTrue(self.roster.serves("practice", "org", "A", "A1"))

    def test_return_to_same_site_is_a_new_admission(self):
        token = self.prepare()
        away = self.roster.transfer("out", self.period, "org", "B", at=self.now)
        self.now += timedelta(minutes=1)
        self.roster.transfer("back", away, "org", "A", at=self.now)
        with self.assertRaises(PermissionError):
            self.take(token)

    def test_requires_all_operations_same_store_session_and_selection(self):
        for missing in ("roster", "schedule", "coordinate"):
            rights = {"roster", "schedule", "coordinate"} - {missing}
            user, selected, _ = self.login(missing, rights)
            with self.assertRaises(PermissionError):
                self.review.prepare(user, selected, self.original, self.candidate)
        different_store = PortalAccounts()
        with self.assertRaises(ValueError):
            RebookingReview(different_store, self.roster, self.readiness)
        token = self.prepare()
        other = self.store.sign_in("coordinator", verified=True)
        selected = other.switch(self.grant.id)
        with self.assertRaises(PermissionError):
            self.review.take(other, selected, token)
        self.user.switch(self.grant.id)
        with self.assertRaises(PermissionError):
            self.take(token)

    def test_supersession_and_cancellation_during_progress(self):
        prior = self.prepare()
        current = self.prepare()
        with self.assertRaises(PermissionError):
            self.take(prior)
        self.review.cancel()
        with self.assertRaises(PermissionError):
            self.take(current)
        token = self.prepare()
        self.during_progress = self.review.cancel
        with self.assertRaises(PermissionError):
            self.take(token)
        with self.assertRaises(PermissionError):
            self.prepare()

    def test_two_concurrent_takes_release_one_pair(self):
        token = self.prepare()
        barrier = Barrier(2)

        def attempt(_):
            barrier.wait(timeout=5)
            try:
                return self.take(token)
            except PermissionError:
                return None

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(attempt, range(2)))
        self.assertCountEqual(results, [(self.original, self.candidate), None])
