from dataclasses import replace
from datetime import datetime, timedelta, timezone
from unittest import TestCase
from unittest.mock import patch

from open_practice.patient_portal.accounts import PortalAccounts
from open_practice.patient_portal.facility_calendar import CalendarVisit
from open_practice.patient_portal.follow_up import require_follow_up
from open_practice.patient_portal.roster import FacilityRoster, ServicePeriod


class FollowUpTests(TestCase):
    def setUp(self):
        self.now = datetime(2027, 1, 4, 11, tzinfo=timezone.utc)
        self.day = timedelta(days=1)
        self.minute = timedelta(minutes=1)
        self.store = PortalAccounts(clock=lambda: self.now)
        self.roster = FacilityRoster(clock=lambda: self.now)
        self.period = self.roster.admit("admit", ServicePeriod("practice", "org", "A", "A1",
                                                              self.now - self.day))
        self.original = CalendarVisit("practice", "org", "A", "A1", self.period.start, "provider",
                                      self.now - 20 * self.minute, self.now)
        self.candidate = replace(self.original, start=self.original.start + self.day,
                                 end=self.original.end + self.day)
        self.clinician = self.staff("clinician", expires_at=self.candidate.end)
        self.session = self.store.sign_in("clinician", verified=True)
        self.selection = self.session.switch(self.clinician.id)

    def staff(self, actor, operations=("conduct_rounds", "schedule"), **kwargs):
        return self.store.add_login(actor, "practice", "staff", "worker-" + actor,
                                    operations=operations, evidence="assignment-" + actor, **kwargs)

    def check_follow_up(self):
        return require_follow_up(self.session, self.selection, self.clinician, self.roster,
                                 self.original, self.candidate)

    def test_end_boundary_is_inclusive_and_both_operations_are_rechecked(self):
        self.roster.discharge("end", self.period, at=self.candidate.end)
        self.assertEqual(self.check_follow_up(), self.clinician)
        self.assertEqual([d.operation for d in self.store.decisions],
                         ["conduct_rounds", "schedule", "conduct_rounds", "schedule"])

    def test_partial_staff_permissions_or_facility_cannot_read_roster(self):
        facility = self.store.add_login("coordinator", "practice", "facility", "org", site="A",
                                        evidence="membership", operations={"roster", "schedule", "coordinate"})
        with patch.object(self.roster, "active_period") as lookup:
            for actor, grant in (("coordinator", facility), ("scheduler", self.staff("scheduler", {"schedule"})),
                                 ("rounds", self.staff("rounds", {"conduct_rounds"}))):
                user = self.store.sign_in(actor, verified=True)
                selection = user.switch(grant.id)
                with self.assertRaises(PermissionError):
                    require_follow_up(user, selection, grant, self.roster,
                                      self.original, self.candidate)
            lookup.assert_not_called()

    def test_another_clinician_or_switched_selection_is_not_the_assignment(self):
        other = self.staff("other")
        user = self.store.sign_in("other", verified=True)
        selection = user.switch(other.id)
        with self.assertRaises(PermissionError):
            require_follow_up(user, selection, self.clinician, self.roster,
                              self.original, self.candidate)
        self.session.switch(self.clinician.id)
        with self.assertRaises(PermissionError):
            self.check_follow_up()

    def test_revoked_and_reissued_assignment_does_not_inherit_follow_up(self):
        self.store.revoke(self.clinician.id)
        with self.assertRaises(PermissionError):
            self.check_follow_up()
        fresh = self.store.add_login("clinician", "practice", "staff", self.clinician.subject,
                                     evidence="replacement", operations=self.clinician.operations)
        self.selection = self.session.switch(fresh.id)
        with self.assertRaises(PermissionError):
            self.check_follow_up()

    def test_every_scope_field_is_fixed_including_provider_and_admission(self):
        for change in (dict(practice="other"), dict(organization="other"), dict(site="B"),
                       dict(resident="A2"), dict(provider="cover"), dict(service_start=self.now)):
            with self.subTest(change=change), self.assertRaises(PermissionError):
                require_follow_up(self.session, self.selection, self.clinician, self.roster,
                                  self.original, replace(self.candidate, **change))
        self.roster.admit("other", replace(self.period, practice="other"))
        self.original = replace(self.original, practice="other")
        self.candidate = replace(self.candidate, practice="other")
        with self.assertRaises(PermissionError):
            self.check_follow_up()

    def test_require_later_day_and_full_duration(self):
        for invalid in (None, self.original, replace(self.original, start=self.now, end=self.now + 20 * self.minute),
                        replace(self.candidate, start=self.candidate.start + self.minute),
                        replace(self.candidate, start=self.candidate.start - self.minute)):
            with self.subTest(visit=invalid), self.assertRaises(ValueError):
                require_follow_up(self.session, self.selection, self.clinician, self.roster,
                                  self.original, invalid)

    def test_grant_and_admission_must_both_cover_the_last_minute(self):
        original = self.candidate
        self.candidate = replace(original, start=original.start + self.minute, end=original.end + self.minute)
        with self.assertRaises(PermissionError):
            self.check_follow_up()
        self.candidate = original
        self.roster.discharge("early", self.period, at=original.end - self.minute)
        with self.assertRaises(PermissionError):
            self.check_follow_up()

    def test_transfer_and_readmission_cannot_restore_the_old_relationship(self):
        moved = self.roster.transfer("transfer", self.period, "org", "B", at=self.now)
        with self.assertRaises(PermissionError):
            self.check_follow_up()
        self.now += self.minute
        self.roster.transfer("return", moved, "org", "A", at=self.now)
        with self.assertRaises(PermissionError):
            self.check_follow_up()

    def test_future_transfer_after_first_lookup_invalidates_snapshot(self):
        def lookup(*_):
            self.roster.transfer("move", self.period, "org", "B", at=self.candidate.start)
            return self.period

        with patch.object(self.roster, "active_period", lookup), self.assertRaises(PermissionError):
            self.check_follow_up()

    def test_grant_expiring_during_final_roster_read_blocks_follow_up(self):
        def slow_check(_):
            self.now = self.clinician.expires_at
            return True

        with patch.object(self.roster, "is_current", slow_check), self.assertRaises(PermissionError):
            self.check_follow_up()
