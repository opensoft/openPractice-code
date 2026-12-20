from dataclasses import fields, replace
from datetime import datetime, timedelta, timezone
from unittest import TestCase

from open_practice.patient_portal.accounts import PortalAccounts
from open_practice.patient_portal.facility_calendar import CalendarVisit, FacilityCalendar
from open_practice.patient_portal.roster import FacilityRoster, ServicePeriod


class FacilityCalendarTests(TestCase):
    def setUp(self):
        self.now = datetime(2027, 1, 11, 9, tzinfo=timezone.utc)
        self.hour = timedelta(hours=1)
        self.store = PortalAccounts(clock=lambda: self.now)
        self.session = self.store.sign_in("coordinator", verified=True)
        self.east = self.membership("east")
        self.west = self.membership("west")
        self.selection = self.session.switch(self.east.id)
        self.roster = FacilityRoster(clock=lambda: self.now)
        self.period = self.roster.admit(
            "admission", ServicePeriod("north", "org", "east", "r1", self.now - self.hour)
        )
        self.visit = CalendarVisit("north", "org", "east", "r1", self.period.start,
                                   "provider", self.now + self.hour, self.now + 2 * self.hour)
        self.rows = [self.visit]
        self.calendar = FacilityCalendar(self.store, self.roster, lambda: iter(self.rows))

    def membership(self, site, *, operations=("roster", "schedule"), **kwargs):
        return self.store.add_login("coordinator", "north", "facility", "org", site=site,
                                    evidence="membership-" + site, operations=operations, **kwargs)

    def entries(self):
        return self.calendar.entries(self.session, self.selection)

    def prepare(self):
        return self.calendar.prepare(self.session, self.selection)

    def collect(self, reference):
        return self.calendar.collect(self.session, self.selection, reference)

    def test_selected_practice_organization_site_admission_and_order(self):
        self.roster.admit("second", replace(self.period, resident="r2"))
        self.roster.admit("other-practice", replace(self.period, practice="south"))
        self.roster.admit("other-site", replace(self.period, site="west", resident="r3"))
        self.roster.admit("other-org", replace(self.period, organization="other", resident="r4"))
        early = replace(self.visit, start=self.period.start, end=self.now)
        same_time = replace(self.visit, resident="r2")
        self.rows = [same_time, replace(self.visit, resident="absent"),
                     replace(self.visit, service_start=self.period.start - self.hour),
                     replace(self.visit, practice="south"), replace(self.visit, site="west", resident="r3"),
                     replace(self.visit, organization="other", resident="r4"), self.visit, early]
        expected = (early, self.visit, same_time)
        self.assertEqual(self.entries(), expected)
        reference = self.prepare()
        self.rows.reverse()
        self.rows.append(replace(self.visit, practice="south", provider="other"))
        self.assertEqual(self.collect(reference), expected)

    def test_both_permissions_required_before_read_and_no_implicit_export_or_finance(self):
        def forbidden_read():
            self.fail("Unapproved selection reached the appointment reader.")

        calendar = FacilityCalendar(self.store, self.roster, forbidden_read)
        staff = self.store.add_login("coordinator", "north", "staff", "employee",
                                     operations={"schedule"}, evidence="staff")
        for grant in (staff, self.membership("roster", operations={"roster"}),
                      self.membership("schedule", operations={"schedule"}),
                      self.membership("finance", operations={"finance", "roster"})):
            selection = self.session.switch(grant.id)
            with self.assertRaises(PermissionError):
                calendar.entries(self.session, selection)
            with self.assertRaises(PermissionError):
                calendar.prepare(self.session, selection)
        self.selection = self.session.switch(self.east.id)
        row, = self.collect(self.prepare())
        self.assertEqual({f.name for f in fields(row)}, {"practice", "organization", "site",
                         "resident", "provider", "service_start", "start", "end"})
        for operation in ("finance", "export"):
            with self.assertRaises(PermissionError):
                self.session.require(self.selection, operation)

    def test_positive_duration_offset_and_complete_service_interval(self):
        local = timezone(timedelta(hours=-7))
        normalized = replace(self.visit, start=self.visit.start.astimezone(local))
        self.assertEqual(normalized.start.tzinfo, timezone.utc)
        naive = self.now.replace(tzinfo=None)
        for key in ("service_start", "start", "end"):
            with self.assertRaises(ValueError):
                replace(self.visit, **{key: naive})
        with self.assertRaises(ValueError):
            replace(self.visit, end=self.visit.start)
        self.roster.discharge("end", self.period, at=self.visit.end)
        self.rows.extend([replace(self.visit, start=self.period.start - self.hour),
                          replace(self.visit, end=self.visit.end + self.hour)])
        self.assertEqual(self.entries(), (self.visit,))
        self.now = self.visit.end
        self.assertEqual(self.entries(), ())

    def test_transfer_and_same_site_readmission_do_not_revive_old_visits(self):
        reference = self.prepare()
        elsewhere = self.roster.transfer("move", self.period, "org", "west", at=self.now)
        self.assertEqual(self.entries(), ())
        with self.assertRaises(PermissionError):
            self.collect(reference)
        self.selection = self.session.switch(self.west.id)
        self.assertEqual(self.entries(), ())
        self.now = self.visit.start
        self.roster.transfer("return", elsewhere, "org", "east", at=self.now)
        self.selection = self.session.switch(self.east.id)
        self.assertEqual(self.entries(), ())
        fresh = replace(self.visit, service_start=self.now)
        self.rows.append(fresh)
        self.assertEqual(self.entries(), (fresh,))

    def test_revoke_and_grant_reissue_cannot_recover_old_preview(self):
        reference = self.prepare()
        self.store.revoke(self.east.id)
        with self.assertRaises(PermissionError):
            self.collect(reference)
        with self.assertRaises(PermissionError):
            self.entries()
        new = self.store.add_login("coordinator", "north", "facility", "org", site="east",
                                   evidence="new-proof", operations={"roster", "schedule"})
        self.selection = self.session.switch(new.id)
        with self.assertRaises(PermissionError):
            self.collect(reference)
        self.assertEqual(self.collect(self.prepare()), (self.visit,))

    def test_unknown_reference_other_session_and_repeated_switch(self):
        reference = self.prepare()
        with self.assertRaises(PermissionError):
            self.collect("unknown")
        again = self.store.sign_in("coordinator", verified=True)
        context = again.switch(self.east.id)
        with self.assertRaises(PermissionError):
            self.calendar.collect(again, context, reference)
        self.assertEqual(self.collect(reference), (self.visit,))
        self.session.switch(self.west.id)
        self.selection = self.session.switch(self.east.id)
        with self.assertRaises(PermissionError):
            self.collect(reference)
        token = self.prepare()
        self.session.logout()
        with self.assertRaises(PermissionError):
            self.collect(token)

    def test_visible_addition_cancellation_and_reschedule_invalidate_preview(self):
        later = replace(self.visit, start=self.visit.end, end=self.visit.end + self.hour)
        for changed in ([], [later], [replace(self.visit, provider="changed")], [self.visit, later]):
            reference = self.prepare()
            self.rows = changed
            with self.assertRaises(PermissionError):
                self.collect(reference)
            self.rows = [self.visit]
            with self.assertRaises(PermissionError):
                self.collect(reference)

    def test_parallel_account_registries_never_share_rows(self):
        other = PortalAccounts(clock=lambda: self.now)
        session = other.sign_in("coordinator", verified=True)
        grant = other.add_login("coordinator", "north", "facility", "org", site="east",
                                operations={"roster", "schedule"}, evidence="other-proof")
        context = session.switch(grant.id)
        calendar = FacilityCalendar(self.store, self.roster, lambda: self.fail("Read outside practice"))
        with self.assertRaises(PermissionError):
            calendar.entries(session, context)
        with self.assertRaises(PermissionError):
            calendar.prepare(session, context)

    def test_lazy_source_revokes_membership_even_for_empty_result(self):
        def read():
            yield from ()
            self.store.revoke(self.east.id)

        self.calendar = FacilityCalendar(self.store, self.roster, read)
        with self.assertRaises(PermissionError):
            self.entries()

    def test_discharge_after_last_row_blocks_collection(self):
        reference = self.prepare()

        def read():
            yield self.visit
            self.roster.discharge("discharge", self.period, at=self.now)

        self.rows = read()
        with self.assertRaises(PermissionError):
            self.collect(reference)

    def test_selection_changed_during_read_blocks_late_result(self):
        reference = self.prepare()

        def read():
            yield self.visit
            self.session.switch(self.west.id)

        self.rows = read()
        with self.assertRaises(PermissionError):
            self.collect(reference)

    def test_membership_expiry_during_read_and_unexpected_record_type(self):
        self.rows.append({"visit": self.visit, "finance": 7500})
        with self.assertRaises(ValueError):
            self.entries()
        expires = self.now + self.hour
        grant = self.membership("limited", expires_at=expires)
        self.selection = self.session.switch(grant.id)

        def read():
            self.now = expires
            return ()

        self.calendar = FacilityCalendar(self.store, self.roster, read)
        with self.assertRaises(PermissionError):
            self.prepare()
