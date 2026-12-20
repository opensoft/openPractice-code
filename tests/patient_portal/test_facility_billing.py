from datetime import datetime, timedelta, timezone
from itertools import product
from unittest import TestCase
from unittest.mock import patch
from zoneinfo import ZoneInfo

from open_practice.patient_portal import facility_billing as fb
from open_practice.patient_portal.accounts import PortalAccounts
from open_practice.patient_portal.roster import FacilityRoster, ServicePeriod


class FacilityBillingTests(TestCase):
    def setUp(self):
        self.now = datetime(2027, 1, 4, 8, tzinfo=timezone.utc)
        self.start = self.now - timedelta(days=1)
        self.end = self.now + timedelta(days=1)
        self.store = PortalAccounts(clock=lambda: self.now)
        self.roster = FacilityRoster(clock=lambda: self.now)
        self.period = ServicePeriod("practice", "org", "B", "B1", self.start)
        self.roster.admit("first", self.period)
        self.agreement = fb.Agreement("practice", "org", "B", "v1", self.start, self.end)
        self.billing = fb.FacilityBilling(self.store, self.roster, self.agreement, clock=lambda: self.now)
        self.service = fb.Service("visit", "B1", self.now, "guardian")
        self.split = fb.Allocation(30000, 7500, 4500, 18000, patient_paid=1000, insurance_paid=12000)
        self.billing.record(self.service, self.split, decision="confirmed")
        staff = self.store.add_login("reviewer", "practice", "staff", "employee",
                                     operations={"manage_billing"}, evidence="assignment")
        self.staff = self.store.sign_in("reviewer", verified=True)
        self.admin = self.staff.switch(staff.id)
        self.grant = self.finance()
        self.user = self.store.sign_in("finance", verified=True)
        self.selection = self.user.switch(self.grant.id)
        self.own = {"facility": 7500}

    def finance(self, actor="finance", practice="practice", org="org", site="B", **kwargs):
        return self.store.add_login(actor, practice, "facility", org, site=site,
                                    operations={"finance"}, evidence="membership", **kwargs)

    def visible(self, fields=fb.FIELDS, **kwargs):
        self.billing.set_visibility(self.staff, self.admin, fields, authority="director", **kwargs)

    def authorize(self, **kwargs):
        self.billing.authorize(self.staff, self.admin, "visit", authority="proof", **kwargs)

    def view(self, reference="visit"):
        return self.billing.view(self.user, self.selection, reference)

    def defer(self):
        return self.billing.defer(self.user, self.selection, "visit")

    def collect(self, token):
        return self.billing.collect(self.user, self.selection, token)

    def test_all_sixteen_screen_and_deferred_disclosures_omit_hidden_fields_and_totals(self):
        self.assertEqual(self.view(), self.own)
        self.authorize()
        self.assertEqual(self.view(), self.own)
        amounts = {"patient_billed": 4500, "patient_paid": 1000,
                   "insurance_billed": 18000, "insurance_paid": 12000}
        for mask in product((False, True), repeat=4):
            fields = {field for field, enabled in zip(amounts, mask) if enabled}
            with self.subTest(fields=fields):
                self.visible(fields)
                expected = self.own | {field: amounts[field] for field in fields}
                self.assertEqual(self.view(), expected)
                self.assertEqual(self.collect(self.defer()), expected)
                self.assertEqual(self.billing.decisions[-1].fields, frozenset(expected))

    def test_service_authority_is_separate_scoped_and_expires(self):
        self.visible()
        self.assertEqual(self.view(), self.own)
        until = self.now + timedelta(hours=1)
        self.authorize(fields={"patient_paid"}, expires_at=until)
        self.assertEqual(self.view(), self.own | {"patient_paid": 1000})
        other = fb.Service("second", "B1", self.now, "guardian")
        self.billing.record(other, self.split, decision="another")
        self.assertEqual(self.view("second"), self.own)
        token = self.defer()
        self.now = until
        self.assertEqual(self.collect(token), self.own)
        self.assertEqual(self.view(), self.own)

    def test_switching_context_rechecks_policy_and_original_permission_ceiling(self):
        self.visible({"patient_billed", "insurance_paid"})
        self.authorize()
        token = self.defer()
        staff = self.store.add_login("finance", "practice", "staff", "second-employee",
                                     operations={"manage_billing"}, evidence="assignment-2")
        selected = self.user.switch(staff.id)
        with self.assertRaises(PermissionError):
            self.collect(token)
        self.billing.set_visibility(self.user, selected, {"patient_billed", "patient_paid"},
                                    authority="revised")
        self.selection = self.user.switch(self.grant.id)
        self.assertEqual(self.collect(token), self.own | {"patient_billed": 4500})
        self.assertEqual(self.view(), self.own | {"patient_billed": 4500, "patient_paid": 1000})
        self.billing.withdraw(self.staff, self.admin, "visit", authority="withdrawal")
        self.assertEqual(self.collect(token), self.own)
        self.authorize()
        self.assertEqual(self.collect(token), self.own)
        self.assertEqual(self.collect(self.defer()), self.view())

    def test_expiring_practice_decision_withholds_even_zero_or_paid_values(self):
        until = self.now + timedelta(hours=1)
        self.visible(expires_at=until)
        self.authorize()
        token = self.defer()
        self.now = until
        self.assertEqual(self.collect(token), self.own)
        self.now = self.end
        with self.assertRaises(PermissionError):
            self.view()

    def test_reenabling_practice_visibility_never_expands_an_old_request(self):
        self.authorize()
        self.visible()
        token = self.defer()
        self.visible({"insurance_paid"})
        self.visible()
        self.assertEqual(self.collect(token), self.own | {"insurance_paid": 12000})
        self.assertEqual(self.collect(self.defer()), self.view())

    def test_only_scoped_practice_billing_staff_can_expand_authority(self):
        grants = [self.grant]
        for practice, operations in (("other", {"manage_billing"}), ("practice", {"review"})):
            actor = "staff-" + practice
            grants.append(self.store.add_login(actor, practice, "staff", actor,
                                               operations=operations, evidence="proof"))
        for actor, grant in zip(("finance", "staff-other", "staff-practice"), grants):
            session = self.store.sign_in(actor, verified=True)
            selected = session.switch(grant.id)
            with self.assertRaises(PermissionError):
                self.billing.set_visibility(session, selected, fb.FIELDS, authority="self")
            with self.assertRaises(PermissionError):
                self.billing.authorize(session, selected, "visit", authority="self")
        self.assertTrue(all(not event.allowed for event in self.billing.decisions))
        self.assertEqual(self.view(), self.own)
        self.visible()
        change = self.billing.decisions[-1]
        self.assertEqual((change.agreement, change.at, change.actor, change.authority),
                         (self.agreement, self.now, "reviewer", "director"))
        with self.assertRaises(ValueError):
            self.visible({"patient_billed", "adjusted"})

    def test_finance_scope_denies_wrong_site_organization_practice_roster_and_store(self):
        roster = self.store.add_login("worker", "practice", "facility", "org", site="B",
                                      operations={"roster", "coordinate"}, evidence="membership")
        wrong = (self.finance(practice="other"), self.finance(site="A"), self.finance(org="other"), roster)
        for grant in wrong:
            actor = "worker" if grant is roster else "finance"
            session = self.store.sign_in(actor, verified=True)
            selection = session.switch(grant.id)
            with self.assertRaises(PermissionError):
                self.billing.view(session, selection, "visit")
        foreign = PortalAccounts()
        grant = foreign.add_login("finance", "practice", "facility", "org", site="B",
                                  operations={"finance"}, evidence="membership")
        session = foreign.sign_in("finance", verified=True)
        selection = session.switch(grant.id)
        with self.assertRaises(PermissionError):
            self.billing.view(session, selection, "visit")
        self.assertFalse(self.billing.decisions[-1].allowed)

    def test_revocation_and_reissue_do_not_restore_a_link(self):
        token = self.defer()
        self.store.revoke(self.grant.id)
        with self.assertRaises(PermissionError):
            self.collect(token)
        replacement = self.store.add_login("finance", "practice", "facility", "org", site="B",
                                           operations={"finance"}, evidence="replacement")
        self.selection = self.user.switch(replacement.id)
        with self.assertRaises(PermissionError):
            self.collect(token)
        with self.assertRaises(PermissionError):
            self.collect("invalid-request-token")
        self.assertNotIn("invalid-request-token", repr(self.billing.decisions))
        self.assertIsNone(self.billing.decisions[-1].reference)
        self.assertEqual(self.view(), self.own)

    def test_transfer_and_readmission_do_not_restore_a_previous_service(self):
        token = self.defer()
        self.now += timedelta(hours=1)
        transferred = self.roster.transfer("transfer", self.period, "elsewhere", "D", at=self.now)
        with self.assertRaises(PermissionError):
            self.view()
        self.now += timedelta(hours=1)
        self.roster.transfer("return", transferred, "org", "B", at=self.now)
        with self.assertRaises(PermissionError):
            self.collect(token)
        with self.assertRaises(PermissionError):
            self.authorize()

    def test_same_instant_readmission_does_not_absorb_the_previous_service(self):
        token = self.defer()
        self.roster.discharge("discharge", self.period, at=self.now)
        self.roster.admit("return", ServicePeriod("practice", "org", "B", "B1", self.now))
        with self.assertRaises(PermissionError):
            self.collect(token)
        with self.assertRaises(PermissionError):
            self.view()

    def during_lookup(self, callback, method="active_period"):
        original = getattr(self.roster, method)

        def delayed(*scope):
            result = original(*scope)
            callback()
            return result

        return patch.object(self.roster, method, delayed)

    def test_discharge_during_lookup_denies_the_first_collection(self):
        self.visible()
        self.authorize()
        token = self.defer()

        def discharge():
            self.roster.discharge("departure", self.period, at=self.now)

        with self.during_lookup(discharge), self.assertRaises(PermissionError):
            self.collect(token)
        self.assertFalse(self.billing.decisions[-1].allowed)

    def test_repeated_local_hour_is_not_the_same_service_time(self):
        local = ZoneInfo("America/New_York")
        early = datetime(2027, 11, 7, 1, 30, tzinfo=local, fold=0)
        late = early.replace(fold=1)
        agreement = fb.Agreement("practice", "org", "B", "v2", late.replace(minute=15))
        self.assertNotEqual(fb.Service("v", "B1", early, "g"), fb.Service("v", "B1", late, "g"))
        self.assertFalse(agreement.covers(early))
        self.assertTrue(agreement.covers(late))

    def test_recheck_finance_and_staff_after_roster_lookup(self):
        token = self.defer()
        staff, = self.staff.my_accounts()
        with self.during_lookup(lambda: self.store.revoke(staff.id)), self.assertRaises(PermissionError):
            self.authorize()
        with self.during_lookup(lambda: self.store.revoke(self.grant.id)), self.assertRaises(PermissionError):
            self.collect(token)
        self.assertFalse(self.billing.decisions[-1].allowed)

    def test_revocation_during_final_roster_check_blocks_prepared_summary(self):
        self.visible()
        self.authorize()
        token = self.defer()
        with self.during_lookup(lambda: self.store.revoke(self.grant.id), "is_current"):
            with self.assertRaises(PermissionError):
                self.collect(token)
        self.assertFalse(self.billing.decisions[-1].allowed)

    def test_expiration_during_final_roster_check_hides_other_amounts(self):
        deadline = self.now + timedelta(minutes=1)
        self.authorize(expires_at=deadline)
        self.visible()
        token = self.defer()
        with self.during_lookup(lambda: setattr(self, "now", deadline), "is_current"):
            self.assertEqual(self.collect(token), self.own)
        self.assertEqual(self.billing.decisions[-1].at, deadline)

    def test_recheck_disclosure_clock_after_roster_lookup(self):
        until = self.now + timedelta(minutes=1)
        self.authorize(expires_at=until)
        self.visible()
        token = self.defer()
        with self.during_lookup(lambda: setattr(self, "now", until)):
            self.assertEqual(self.collect(token), self.own)
        self.assertEqual(self.billing.decisions[-1].at, until)

    def test_unresolved_remainder_then_confirmed_outcome_replay_and_linked_correction(self):
        self.visible()
        self.authorize()
        b = self.billing
        pending = fb.Allocation(30000, 7500, 0, 0, held=22500)
        b.record(self.service, pending, decision="held", replaces="confirmed")
        self.assertEqual(self.view(), self.own)
        token = self.defer()
        updated = fb.Allocation(30000, 7500, 5500, 17000, patient_paid=0)
        for _ in range(2):
            b.record(self.service, updated, decision="updated", replaces="held")
        b.record(self.service, self.split, decision="confirmed")
        self.assertEqual(self.collect(token), self.own)
        self.assertEqual(self.view(), self.own | {"patient_billed": 5500, "patient_paid": 0,
                                                  "insurance_billed": 17000})
        with self.assertRaises(ValueError):
            b.record(self.service, pending, decision="updated", replaces="held")
        with self.assertRaises(ValueError):
            b.record(self.service, pending, decision="stale", replaces="held")
        changed = fb.Service("visit", "B1", self.now, "different-guarantor")
        with self.assertRaises(ValueError):
            b.record(changed, pending, decision="bad", replaces="updated")

    def test_single_party_shares_and_no_facility_liability(self):
        for n, amounts in enumerate(((30000, 0, 0), (0, 30000, 0), (0, 0, 30000), (0, 4500, 25500))):
            reference = f"line-{n}"
            line = fb.Service(reference, "B1", self.start, "guardian")
            self.billing.record(line, fb.Allocation(30000, *amounts), decision=reference)
            self.assertEqual(self.view(reference), {"facility": amounts[0]})

    def test_reject_unreconciled_invalid_or_wrong_date_inputs(self):
        for amounts in ((100, 0, 0, 99), (100, 1, -1, 100), (100, True, 0, 99),
                        (100, 1.0, 0, 99), (100, 0, 50, 50, 51), (100, 0, 50, 50, 0, False)):
            with self.assertRaises(ValueError):
                fb.Allocation(*amounts)
        with self.assertRaises(ValueError):
            fb.Agreement("practice", "org", "B", "v2", self.end, self.end)
        early = fb.Service("early", "B1", self.start - timedelta(seconds=1), "guardian")
        with self.assertRaises(ValueError):
            self.billing.record(early, self.split, decision="early")
