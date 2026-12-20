"""Exercise the integration of the three independent models with fictional identities."""
from contextlib import closing
from datetime import timedelta
from http.client import HTTPConnection
import re
from threading import Thread
import unittest
from urllib.parse import urlencode

from open_practice.patient_portal.accounts import Member
from open_practice.patient_portal.facility_billing import Allocation
from open_practice.patient_portal.roster import ServicePeriod

from lab import ACTOR, NOW, PRACTICE, Lab, groups
from server import serve
from views import document

MY_ACCOUNTS = "My Accounts"
NIA = "Nia Lane"


class PreviewForms(unittest.TestCase):
    def test_access_change_during_booking_returns_a_fresh_account_picker(self):
        self.check_stale_picker(reapprove=False)

    def test_reapproval_during_booking_requires_a_fresh_search(self):
        self.check_stale_picker(reapprove=True)

    def check_stale_picker(self, reapprove):
        lab = Lab()
        for action in ("login", "signin", "add", "register", "review", "family", "find"):
            lab.act(action, {"person": ["nia", "eli"]})
        lab.store.revoke(next(g.id for g in lab.session.my_accounts() if g.subject == "eli"))
        if reapprove:
            fresh, = lab.session.register_family(PRACTICE, "fresh", [Member("eli", "dependent")])
            lab.store.approve_patient(fresh, "eli", evidence="new-review", operations={"view", "schedule"})
        with serve(port=0) as server:
            server.walkthroughs["old"] = lab
            with closing(HTTPConnection("127.0.0.1", server.server_port, timeout=5)) as connection:
                connection.request("POST", "/", urlencode({"token": "old", "action": "book-0"}),
                                   {"Content-Type": "application/x-www-form-urlencoded"})
                server.handle_request()
                response = connection.getresponse()
                self.assertEqual(response.status, 200)
                page = response.read().decode()
            self.assertIn('role="alert"', page)
            self.assertIn(MY_ACCOUNTS, page)
            self.assertIn(NIA, page)
            self.assertEqual("Eli Lane" in page, reapprove)
            self.assertNotIn("40 min together", page)
            self.assertNotIn("book-0", page)
            self.assertFalse(lab.booked)
            self.assertFalse(lab.options)
            self.assertIsNone(lab.selection)
            self.assertIn(re.search('name="token" value="([^"]+)"', page)[1], server.walkthroughs)

    def test_a_stale_form_cannot_replay_and_tabs_stay_separate(self):
        with serve(port=0) as server:
            thread = Thread(target=server.serve_forever, daemon=True)
            thread.start()
            self.addCleanup(thread.join, 2)
            connection = HTTPConnection("127.0.0.1", server.server_port, timeout=5)
            self.addCleanup(connection.close)

            def request(**fields):
                if fields:
                    connection.request("POST", "/", urlencode(fields),
                                       {"Content-Type": "application/x-www-form-urlencoded"})
                else:
                    connection.request("GET", "/")
                response = connection.getresponse()
                return response.status, response.read().decode()

            def form(page):
                return re.search('name="token" value="([^"]+)"', page)[1]

            try:
                first = form(request()[1])
                second = form(request()[1])
                status, login = request(token=first, action="login")
                self.assertEqual(status, 200)
                status, accounts = request(token=form(login), action="signin")
                self.assertEqual(status, 200)
                self.assertIn(MY_ACCOUNTS, accounts)
                self.assertEqual(request(token=first, action="login")[0], 409)
                self.assertNotIn(MY_ACCOUNTS, request(token=second, action="planner")[1])
                self.assertIn("Plan rounds", request(token=form(accounts), action="planner")[1])
            finally:
                server.shutdown()


class Walkthrough(unittest.TestCase):
    def setUp(self):
        self.lab = Lab()
        self.act("login")
        self.act("signin")

    def act(self, name, **fields):
        self.lab.act(name, fields)

    def switch_to(self, page):
        self.act("accounts")
        self.act(page)

    def test_representatives_have_independent_permissions_after_withdrawal_and_expiry(self):
        before = self.lab.session.my_accounts()
        self.act("representatives")
        sample = self.lab.operations.representatives
        self.assertTrue(sample.permitted("schedule", "schedule"))
        self.assertTrue(sample.permitted("balances", "balances"))
        self.assertFalse(sample.permitted("balances", "schedule"))
        self.assertFalse(sample.permitted("schedule", "balances"))
        self.act("prepare")
        self.act("revoke")
        self.act("collect")
        self.assertIn("Summary blocked", document(self.lab, "sample"))
        self.assertTrue(sample.permitted("balances", "balances"))
        self.act("advance")
        self.act("advance")
        self.assertFalse(sample.permitted("balances", "balances"))
        self.assertEqual(self.lab.session.my_accounts(), before)

    def test_scheduling_summary_rechecks_expiration_and_staff_authority(self):
        self.act("representatives")
        self.act("prepare")
        self.act("advance")
        self.act("collect")
        self.assertIn("Summary blocked", document(self.lab, "sample"))
        self.lab.store.revoke(self.lab.access("staff", "review").id)
        with self.assertRaises(PermissionError):
            self.act("advance")
        with self.assertRaises(PermissionError):
            document(self.lab, "sample")

    def book_family(self, **fields):
        family = ["maya", "nia", "eli", "theo"]
        self.act("add")
        self.act("register", person=family, **fields)
        self.act("review")
        self.act("family")
        self.act("find", person=family)
        self.act("book-0")
        self.act("prepare")

    def test_each_reminder_needs_its_own_permission_and_common_destination(self):
        self.book_family(reuse=["confirmed"])
        self.act("remind", reminder=["maya", "nia"])
        self.assertIn("Combined reminder preview only.", document(self.lab, "sample"))
        self.act("remind", reminder=["maya", "eli"])
        self.assertIn("same destination", document(self.lab, "sample"))
        self.act("remind", reminder=["maya", "theo"])
        self.assertIn("must allow a shared reminder", document(self.lab, "sample"))
        for invalid in (["mia"], ["maya", "maya"], []):
            with self.assertRaises(ValueError):
                self.act("remind", reminder=invalid)

    def test_separate_contact_and_revocation_withhold_combined_preview(self):
        self.book_family(reuse=["confirmed"], contact=["nia"])
        self.act("remind", reminder=["maya", "nia"])
        self.assertIn("same destination", document(self.lab, "sample"))
        grant = next(g for g in self.lab.preview if g.subject == "nia")
        self.lab.store.revoke(grant.id)
        self.assertNotIn("Nia Lane", document(self.lab, "sample"))
        with self.assertRaises(PermissionError):
            self.act("arrive-nia")

    def test_group_check_in_leaves_intake_and_readiness_pending(self):
        self.book_family()
        original = self.lab.booked
        for _ in range(2):
            self.act("arrivals")
        self.assertEqual([self.lab.prep.status(v) for v in original],
                         ["checked_in", "intake_required", "not_ready", "checked_in"])
        with self.assertRaises(PermissionError):
            self.act("arrive-eli")
        self.act("intake-nia")
        self.act("arrive-nia")
        self.assertEqual(self.lab.prep.status(original[1]), "checked_in")
        self.act("return")
        with self.assertRaises(PermissionError):
            self.act("move", person=["nia"])
        self.assertEqual(original, self.lab.booked)

    def test_check_in_audits_each_grant_and_skips_schedule_only_family_members(self):
        self.act("add")
        self.act("invite")
        self.act("add")
        self.act("register", person=["theo"])
        self.act("review")
        self.act("family")
        self.act("find", person=["maya", "theo"])
        self.act("book-0")
        self.act("prepare")
        ids = {g.subject: g.id for g in self.lab.preview}
        self.act("arrivals")
        self.assertEqual([self.lab.prep.status(v) for v in self.lab.booked], ["restricted", "checked_in"])
        decisions = [(d.grant_ids, d.allowed) for d in self.lab.store.decisions if d.operation == "check_in"]
        self.assertEqual(decisions, [((ids["maya"],), False), ((ids["theo"],), True)])
        with self.assertRaises(PermissionError):
            self.act("arrive-maya")

    def test_individual_check_in_records_only_the_chosen_patient(self):
        self.book_family()
        self.act("arrive-theo")
        theo = next(g.id for g in self.lab.preview if g.subject == "theo")
        decisions = [d.grant_ids for d in self.lab.store.decisions if d.operation == "check_in"]
        self.assertEqual(decisions, [(theo,)])

    def test_cancelled_or_replaced_appointment_cannot_be_checked_in(self):
        self.book_family()
        original = next(a for a in self.lab.booked if a.patient == "maya")
        self.lab.schedule.cancel(ACTOR, original.reference)
        with self.assertRaises(PermissionError):
            self.act("arrive-maya")
        with self.assertRaises(PermissionError):
            self.lab.schedule.current_appointment("another", original.reference)

    def test_arrival_after_move_preview_keeps_all_originals(self):
        self.book_family()
        self.act("return")
        original = self.lab.booked
        self.act("move", person=["maya", "nia"])
        self.assertEqual(self.lab.prep.coord.check_in(ACTOR, original[0]), "checked_in")
        with self.assertRaises(PermissionError):
            self.act("book-0")
        self.assertEqual(original, self.lab.booked)
        self.assertEqual(self.lab.visible_bookings(), list(original))
        self.assertEqual(self.lab.prep.status(original[0]), "checked_in")

    def test_intake_is_hidden_when_only_check_in_and_scheduling_are_granted(self):
        receipt, = self.lab.session.register_family(PRACTICE, "test-nia", [Member("nia", "dependent")])
        self.lab.store.approve_patient(receipt, "nia", evidence="sample", operations={"schedule", "check_in"})
        self.act("family")
        self.act("find", person=["nia"])
        self.act("book-0")
        self.act("prepare")
        page = document(self.lab, "sample")
        self.assertIn("Intake required", page)
        self.assertNotIn("Simulate completed intake", page)
        with self.assertRaises(PermissionError):
            self.act("intake-nia")
        self.assertEqual(self.lab.prep.status(self.lab.booked[0]), "intake_required")

    def test_cancelled_sibling_does_not_block_other_appointments(self):
        self.book_family()
        self.act("remind", reminder=["maya", "nia"])
        self.lab.schedule.cancel(ACTOR, self.lab.booked[1].reference)
        page = document(self.lab, "sample")
        self.assertNotIn(NIA, page)
        self.assertNotIn("Combined reminder preview only.", page)
        with self.assertRaises(PermissionError):
            self.act("arrive-nia")
        self.act("arrivals")
        self.assertEqual([self.lab.prep.status(v) for v in self.lab.visible_bookings()],
                         ["checked_in", "not_ready", "checked_in"])
        self.act("return")
        self.assertIn("3 appointments confirmed", document(self.lab, "sample"))

    def test_next_monday_flags_expiry_and_limits_shared_equipment(self):
        self.act("planner")
        self.act("team")
        for key, count in (("expiry", 2), ("backup", 9), ("scanner", 7), ("leave", 2)):
            self.act("compare", constraint=[key])
            page = document(self.lab, "sample")
            self.assertIn(f"{count} of 9 visits fit", page)
            self.assertIn("January 11", page)
            self.assertIn("credential expires", page)
        self.act("compare", constraint=["both"])
        self.assertIn("9 of 9 visits fit", document(self.lab, "sample"))
        self.assertFalse(self.lab.booked)

    def test_confirmed_shares_are_filtered_for_every_combination(self):
        amounts = {"patient_billed": "$45.00", "patient_paid": "$10.00",
                   "insurance_billed": "$180.00", "insurance_paid": "$120.00"}
        self.act("billing")
        self.act("permit")
        for mask in range(16):
            selected = [key for i, key in enumerate(amounts) if mask & (1 << i)]
            self.act("save", disclose=selected)
            self.switch_to("finance")
            page = document(self.lab, "sample")
            self.assertIn("$75.00", page)
            self.assertNotIn("$300.00", page)
            for key, amount in amounts.items():
                self.assertEqual(amount in page, key in selected)
            self.switch_to("billing")

    def test_facility_summary_rechecks_per_service_permission(self):
        self.act("billing")
        self.act("save", disclose=["patient_billed"])
        self.switch_to("finance")
        self.assertNotIn("$45.00", document(self.lab, "sample"))
        with self.assertRaises(PermissionError):
            self.act("permit")
        self.switch_to("billing")
        self.act("permit")
        self.switch_to("finance")
        self.assertIn("$45.00", document(self.lab, "sample"))
        self.act("prepare")
        self.switch_to("billing")
        self.act("withdraw")
        self.switch_to("finance")
        self.act("collect")
        page = document(self.lab, "sample")
        self.assertIn("Prepared summary", page)
        self.assertIn("$75.00", page)
        self.assertNotIn("$45.00", page)
        self.lab.roster.discharge("departure", self.lab.original_period("B", "B1"), at=NOW)
        with self.assertRaises(PermissionError):
            document(self.lab, "sample")

    def test_practice_and_facility_use_the_same_corrected_allocation(self):
        self.act("billing")
        self.act("save", disclose=["patient_billed", "patient_paid"])
        self.act("permit")
        example = self.lab.operations.billing
        example.billing.record(example.service, Allocation(30000, 8500, 5500, 16000),
                               decision="updated", replaces="sample-split")
        staff = document(self.lab, "sample")
        self.assertIn("Unconfirmed", staff)
        self.switch_to("finance")
        for page in (staff, document(self.lab, "sample")):
            self.assertIn("$85.00", page)
            self.assertIn("$55.00", page)
            self.assertNotIn("$75.00", page)
        with self.assertRaises(PermissionError):
            example.billing.practice_view(self.lab.session, self.lab.selection, example.service.reference)

    def test_fully_held_service_never_implies_zero_on_either_output(self):
        self.act("finance")
        self.act("prepare")
        example = self.lab.operations.billing
        example.billing.record(example.service, Allocation(30000, 0, 0, 0, held=30000),
                               decision="held", replaces="sample-split")
        for action in ("current", "collect"):
            self.act(action)
            page = document(self.lab, "sample")
            self.assertIn("Pending determination", page)
            self.assertNotIn("$", page)
        self.switch_to("billing")
        practice = document(self.lab, "sample")
        self.assertIn("Pending determination", practice)
        self.assertIn("$300.00", practice)
        self.assertNotIn("$0.00", practice)

    def test_reissued_finance_access_opens_fresh_view_without_old_summary(self):
        self.act("finance")
        self.act("prepare")
        self.act("collect")
        self.lab.store.revoke(self.lab.access("facility", "finance").id)
        self.lab.store.add_login(ACTOR, PRACTICE, "facility", "operator-B", site="B",
                                 evidence="replacement", operations={"finance"})
        self.switch_to("finance")
        page = document(self.lab, "sample")
        self.assertIn("$75.00", page)
        self.assertNotIn("View prepared summary", page)
        with self.assertRaises(PermissionError):
            self.act("collect")

    def test_billing_and_planning_remain_separate_from_scheduling(self):
        for grant in self.lab.session.my_accounts():
            self.lab.store.revoke(grant.id)
        self.lab.store.add_login(ACTOR, PRACTICE, "staff", "employee",
                                 evidence="scheduler-role", operations={"schedule"})
        self.lab.store.add_login(ACTOR, PRACTICE, "facility", "another-operator", site="B",
                                 evidence="other-finance", operations={"finance"})
        for action in ("pricing", "finance", "billing", "estimates"):
            with self.assertRaises(PermissionError):
                self.act(action)
        self.act("planner")
        self.assertNotIn("Target margin", document(self.lab, "sample"))

    def test_pricing_calendar_and_practice_margin_are_independent_of_site_override(self):
        self.act("pricing")
        initial = document(self.lab, "sample")
        for text in ("$405.00", "$540.00", "$2,340.00", "$28,080.00", "$7,020.00"):
            self.assertIn(text, initial)
        self.act("calculate", year=["2030"], closure=["none"], rate=["25"], margin=["30"])
        self.assertIn("$2,385.00", document(self.lab, "sample"))
        self.assertEqual(self.lab.margin, 30)
        self.act("calculate", year=["2030"], closure=["first"], rate=["25"], margin=["30"])
        self.assertIn("$2,340.00", document(self.lab, "sample"))
        with self.assertRaises(ValueError):
            self.act("calculate", year=["2027"], closure=["none"], rate=["100"], margin=["5"])
        self.assertEqual(self.lab.margin, 30)
        self.lab.store.revoke(self.lab.access("staff", "manage_coverage").id)
        with self.assertRaises(PermissionError):
            document(self.lab, "sample")

    def test_reissued_manager_grant_retires_override_and_versions_default_once(self):
        self.act("pricing")
        self.act("calculate", year=["2027"], closure=["none"], rate=["10"], margin=["25"])
        pricing = self.lab.operations.pricing
        prior = pricing.projection(self.lab)
        self.assertEqual(prior.quote.per_round, 450)
        original = self.lab.access("staff", "manage_coverage")
        self.lab.store.revoke(original.id)
        self.lab.store.add_login(ACTOR, PRACTICE, "staff", original.subject,
                                 evidence="replacement-manager", operations={"manage_coverage"})
        self.switch_to("pricing")
        current = pricing.projection(self.lab)
        self.assertIsNone(current.override)
        self.assertEqual((current.version, current.quote.per_round), (prior.version + 1, 540))
        self.assertEqual(pricing.projection(self.lab), current)

    def test_changed_practice_margin_versions_the_dated_comparison(self):
        self.act("pricing")
        model = self.lab.operations.pricing
        previous = model.projection(self.lab)
        self.switch_to("planner")
        self.act("recalculate", start=["home"], end=["office"], minutes=["180"], margin=["30"])
        self.switch_to("pricing")
        current = model.projection(self.lab)
        self.assertGreater(current.version, previous.version)
        self.assertNotEqual(current.quote, previous.quote)

    def test_duration_affects_only_one_request_across_roster_and_planner(self):
        self.act("estimates")
        self.act("override")
        self.act("stale")
        page = document(self.lab, "sample")
        self.assertIn("30 min", page)
        self.assertIn("stale", page)
        self.switch_to("site-A")
        self.lab.schedule.add_to_rounds(ACTOR, "A", [groups.Need("A1", "follow-up", 25)])
        roster = document(self.lab, "sample")
        self.assertIn("85 estimated minutes", roster)
        self.assertNotIn("openHealthHub", roster)
        self.switch_to("planner")
        self.assertEqual([r.minutes for r in self.lab.requests("A")], [30, 15, 15, 25])
        self.assertEqual(self.lab.schedule.demand(ACTOR, "A")[0].minutes, 15)
        self.act("split")
        self.assertEqual(sum(row.used for row in self.lab.allocation().rows), 45)
        self.switch_to("estimates")
        self.act("offline")
        self.assertIn("30 min", document(self.lab, "sample"))
        self.act("clear")
        self.switch_to("site-A")
        self.assertIn("55 estimated minutes · 1 awaiting", document(self.lab, "sample"))
        self.switch_to("estimates")
        self.act("chart")
        self.switch_to("site-A")
        self.assertIn("75 estimated minutes", document(self.lab, "sample"))

    def test_revocation_during_duration_review_does_not_return_roster_demand(self):
        self.act("estimates")
        self.act("chart")
        self.switch_to("site-A")
        grant = self.lab.access("facility", "schedule")
        duration = self.lab.operations.duration
        resolve = duration.decision

        def revoke_after_lookup():
            result = resolve()
            self.lab.store.revoke(grant.id)
            return result

        duration.decision = revoke_after_lookup
        with self.assertRaises(PermissionError):
            self.lab.requests("A")

    def test_unapproved_route_and_outage_keep_both_portals_available(self):
        self.act("add")
        self.act("invite")
        self.switch_to("estimates")
        self.act("override")
        self.act("denied")
        page = document(self.lab, "sample")
        self.assertIn("The scheduling route is not approved.", page)
        self.assertIn("30 min", page)
        self.act("offline")
        self.switch_to("site-A")
        self.assertIn("60 estimated minutes", document(self.lab, "sample"))
        self.switch_to("family")
        self.act("find", person=["maya"])
        self.assertIn("30 min together", document(self.lab, "sample"))

    def test_estimate_does_not_follow_readmission_or_a_revoked_provider(self):
        self.act("estimates")
        self.act("override")
        self.lab.roster.discharge("old", self.lab.original_period("A", "A1"), at=NOW)
        self.lab.roster.admit("new", ServicePeriod(PRACTICE, "operator-A", "A", "A1", NOW))
        with self.assertRaises(PermissionError):
            document(self.lab, "sample")
        self.switch_to("site-A")
        self.act("submit", resident=["A1"])
        self.assertEqual(next(n.minutes for n in self.lab.requests("A") if n.patient == "A1"), 15)
        self.switch_to("estimates")
        self.lab.store.revoke(self.lab.access("staff", "conduct_rounds").id)
        with self.assertRaises(PermissionError):
            self.act("clear")

    def test_new_parent_verifies_then_signs_in_without_workplace_access(self):
        self.act("logout")
        self.act("login")
        self.act("signup")
        with self.assertRaises(PermissionError):
            self.act("signin")
        self.act("verify")
        self.assertIsNone(self.lab.session)
        self.act("signin")
        self.assertFalse(self.lab.session.my_accounts())
        for action in ("site-A", "planner", "family"):
            with self.assertRaises(PermissionError):
                self.act(action)
        self.act("add")
        self.act("register", person=["nia", "eli", "theo"])
        self.act("review")
        self.act("family")
        self.act("find", person=["nia", "theo"])
        self.act("book-0")
        self.assertEqual([a.patient for a in self.lab.booked], ["nia", "theo"])

    def test_self_link_is_private_until_review_and_can_be_combined_with_new_patients(self):
        self.act("add")
        self.act("link", person=["nia"])
        self.assertFalse(self.lab.patients())
        self.act("accounts")
        with self.assertRaises(PermissionError):
            self.act("family")
        self.act("add")
        with self.assertRaises(PermissionError):
            self.act("invite")
        self.act("register", person=["nia"])
        self.act("review")
        self.assertCountEqual(self.lab.patients(), ["maya", "nia"])
        self.lab.store.revoke(next(g.id for g in self.lab.session.my_accounts() if g.subject == "maya"))
        self.act("add")
        self.assertNotIn("Accept invitation", document(self.lab, "sample"))

    def test_invitation_is_for_returning_maya_only_and_stays_off_the_form(self):
        self.act("add")
        self.assertNotIn(self.lab.invite, document(self.lab, "sample"))
        self.act("invite", person=["eli"])
        self.assertEqual(self.lab.patients(), ["maya"])
        self.act("logout")
        for action in ("login", "signup", "verify", "signin", "add"):
            self.act(action)
        self.assertNotIn("Accept invitation", document(self.lab, "sample"))
        with self.assertRaises(PermissionError):
            self.act("invite")
        self.assertFalse(self.lab.patients())

    def test_series_is_independent_of_roster_demand_and_rechecks_service(self):
        self.act("site-A")
        initial = self.lab.requests("A")
        self.act("series")
        cadence = [self.lab.cadence]
        self.act("preview", subject=["A4"], cadence=cadence)
        self.assertIn("5 available · 1 pending", document(self.lab, "sample"))
        self.act("preview", subject=["A4"], cadence=cadence, skip=["2027-01-06"])
        self.assertIn("4 available · 1 pending", document(self.lab, "sample"))
        self.assertEqual(self.lab.requests("A"), initial)
        with self.assertRaises(ValueError):
            self.act("preview", subject=["B4"], cadence=cadence)
        self.assertEqual(self.lab.resident, "A4")
        self.lab.roster.discharge("departure", self.lab.original_period("A", "A4"),
                                  at=NOW + timedelta(days=7))
        self.assertEqual([row.status for row in self.lab.occurrences()],
                         ["available", "skipped", "pending", "pending", "pending", "pending"])
        self.lab.now += timedelta(days=7)
        with self.assertRaises(PermissionError):
            document(self.lab, "sample")

    def test_entire_visit_must_fit_before_discharge(self):
        for minutes, expected in ((74, "pending"), (75, "available")):
            with self.subTest(minutes=minutes):
                self.act("site-A")
                self.act("series")
                self.lab.roster.discharge("departure", self.lab.original_period("A", "A1"),
                                          at=NOW + timedelta(minutes=minutes))
                self.assertEqual(self.lab.occurrences()[0].status, expected)
                self.act("logout")
                self.act("login")
                self.act("signin")

    def test_series_clears_skips_on_change_and_holds_unknown_durations(self):
        self.act("site-A")
        self.act("series")
        self.act("preview", subject=["A5"], cadence=["Every fourth Monday"], skip=["2027-01-04"])
        self.assertIn("0 available · 3 pending", document(self.lab, "sample"))
        self.assertFalse(self.lab.skipped)
        self.act("back")
        self.assertEqual(self.lab.page, "roster")

    def test_rebalance_blocks_old_approval_and_keeps_both_reviews(self):
        self.act("planner")
        before = self.lab.routes().best
        self.act("week")
        self.assertEqual(self.lab.proposal.result.proposal[1].patient_minutes, 60)
        self.act("change")
        self.act("approve")
        self.assertEqual(self.lab.proposal.status, "stale")
        self.act("refresh")
        wednesday = self.lab.proposal.result.proposal[1]
        self.assertIn("new-booking", wednesday.scheduled)
        self.assertEqual(wednesday.patient_minutes, 75)
        self.act("approve")
        self.act("back")
        self.act("week")
        self.assertEqual(self.lab.proposal.status, "approved")
        self.assertEqual([p.status for p in self.lab.board.history(ACTOR)], ["stale", "approved"])
        self.assertEqual(self.lab.routes().best, before)

    def test_rebalance_decline_is_final_and_review_requires_active_grant(self):
        self.act("planner")
        self.act("week")
        self.act("decline")
        self.assertIn("Proposal declined", document(self.lab, "sample"))
        with self.assertRaises(ValueError):
            self.act("approve")
        self.lab.store.revoke(self.lab.access("staff").id)
        with self.assertRaises(PermissionError):
            document(self.lab, "sample")

    def test_partial_review_keeps_one_child_out_of_scheduling(self):
        self.act("add")
        self.act("register", person=["maya", "nia", "eli", "theo"], reuse=["confirmed"], contact=["eli"])
        answers = self.lab.intake_answers
        self.assertEqual((answers["eli"].contact, answers["nia"].contact), ("separate", "home"))
        self.assertEqual({a.guarantor for a in answers.values()}, {"guardian"})
        receipt = self.lab.pending["eli"]
        self.act("partial", hold=["eli"])
        self.assertEqual(self.lab.pending, {"eli": receipt})
        self.act("family")
        self.assertNotIn("Eli Lane", document(self.lab, "sample"))
        with self.assertRaises(PermissionError):
            self.act("find", person=["eli"])
        self.act("find", person=["maya", "nia", "theo"])
        self.assertIn("70 min together", document(self.lab, "sample"))
        self.act("accounts")
        self.act("pending")
        self.act("review")
        self.assertFalse(self.lab.intake_answers)
        self.assertEqual(len(self.lab.patients()), 4)
        self.assertFalse(self.lab.patients("pay"))

    def test_household_fields_must_refer_to_selected_people(self):
        self.act("add")
        for details in (dict(contact=["theo"]), dict(reuse=["unconfirmed"])):
            with self.assertRaises(ValueError):
                self.act("register", person=["nia", "eli"], **details)
        self.assertFalse(self.lab.pending)
        self.act("register", person=["nia", "eli"])
        self.assertIsNone(self.lab.intake_answers["nia"].contact)
        with self.assertRaises(ValueError):
            self.act("partial", hold=["maya"])
        self.assertFalse(self.lab.patients())

    def test_split_uses_current_site_queue_and_holds_overflow_until_friday(self):
        self.act("site-A")
        self.act("submit", resident=["A4", "A5"])
        initial = self.lab.requests("A")
        with self.assertRaises(PermissionError):
            self.act("split")
        self.act("accounts")
        self.act("planner")
        self.act("split")
        plan = self.lab.allocation()
        self.assertEqual([r.used for r in plan.rows], [30, 15, 0])
        self.assertEqual([p.need.patient for p in plan.pending], ["A4", "A5"])
        with self.assertRaises(ValueError):
            self.act("friday", facility=["B"])
        self.act("friday", facility=["A"])
        approved = self.lab.allocation()
        self.assertEqual([r.used for r in approved.rows], [30, 15, 15])
        self.assertEqual([p.need.patient for p in approved.pending], ["A5"])
        self.assertEqual(self.lab.requests("A"), initial)
        self.act("site", facility=["B"])
        self.assertFalse(self.lab.friday)
        self.assertNotIn("Resident A1", document(self.lab, "sample"))

    def test_split_rechecks_for_upcoming_discharge_and_staff_revocation(self):
        self.act("planner")
        self.act("split")
        self.lab.roster.discharge("discharge", self.lab.original_period("A", "A3"),
                                  at=NOW + timedelta(days=2, hours=2))
        # The earlier discharge leaves only Monday for A3, so A2 moves to Wednesday.
        monday, wednesday, _ = self.lab.allocation().rows
        self.assertIn("A3", [n.patient for n in monday.assigned])
        self.assertEqual([n.patient for n in wednesday.assigned], ["A2"])
        self.lab.roster.discharge("earlier", self.lab.original_period("A", "A1"),
                                  at=NOW + timedelta(hours=2))
        self.assertEqual([p.need.patient for p in self.lab.allocation().pending], ["A1"])
        self.lab.store.revoke(self.lab.access("staff").id)
        with self.assertRaises(PermissionError):
            document(self.lab, "sample")

    def test_readmission_during_planning_invalidates_requests_from_the_old_period(self):
        self.act("planner")
        self.act("split")
        roster = self.lab.roster
        current = roster.active_period

        def readmit(practice, organization, site, resident):
            if resident == "A2" and current(practice, organization, site, "A1").start < NOW:
                roster.discharge("leave", self.lab.original_period("A", "A1"), at=NOW)
                roster.admit("return", ServicePeriod(PRACTICE, "operator-A", "A", "A1", NOW))
            return current(practice, organization, site, resident)

        roster.active_period = readmit
        with self.assertRaises(PermissionError):
            self.lab.allocation()
        self.assertEqual([r.patient for r in self.lab.requests("A")], ["A2", "A3"])
        self.assertNotIn("Resident A1", document(self.lab, "sample"))

    def test_timing_comparison_changes_future_plans_without_writing_requests(self):
        self.act("planner")
        original = self.lab.requests("A")
        self.act("week")
        self.assertEqual(self.lab.proposal.result.saved_minutes, 60)
        self.act("back")
        self.act("timing")
        self.assertIn("3 samples · 1 excluded", document(self.lab, "sample"))
        self.act("forecast")
        plan = self.lab.routes().best
        self.assertEqual((len(plan.scheduled), plan.drive_minutes, plan.overhead_minutes), (6, 50, 19))
        self.assertEqual(self.lab.requests("A"), original)
        self.act("week")
        self.assertEqual(self.lab.proposal.result.saved_minutes, 65)
        self.assertEqual([p.status for p in self.lab.board.history(ACTOR)], ["stale", "pending"])
        self.act("change")
        self.act("approve")
        self.assertEqual(self.lab.proposal.status, "stale")
        self.act("refresh")
        self.assertIn("new-booking", self.lab.proposal.result.proposal[1].scheduled)
        self.act("back")
        self.act("timing")
        self.act("forecast")
        self.assertEqual(len(self.lab.routes().best.scheduled), 7)

    def test_staff_tools_require_their_own_grants_even_after_switching(self):
        original = next(g for g in self.lab.session.my_accounts() if g.kind == "staff")
        self.act("territories")
        self.lab.store.revoke(original.id)
        with self.assertRaises(PermissionError):
            self.act("hire")
        with self.assertRaises(PermissionError):
            document(self.lab, "sample")
        self.act("accounts")
        self.lab.store.add_login(ACTOR, PRACTICE, "staff", original.subject,
                                 evidence="new-shift", operations={"schedule"})
        page = document(self.lab, "sample")
        for name in ("Territories", "Relationships", "Provider rounds"):
            self.assertNotIn(name, page)
        for action in ("territories", "relationships", "provider"):
            with self.assertRaises(PermissionError):
                self.act(action)

    def test_facility_coordinator_and_clinician_share_only_progress(self):
        self.act("site-A")
        with self.assertRaises(PermissionError):
            self.act("readiness")
        self.act("accounts")
        self.act("provider")
        self.act("skip-v8")
        self.act("accounts")
        self.act("site-B")
        self.act("readiness")
        with self.assertRaises(PermissionError):
            self.act("start-v7")
        html = document(self.lab, "sample")
        for detail in ("Wrapped", "Chart assigned", "Billing", "Operating profit", "Resident A"):
            self.assertNotIn(detail, html)
        self.act("ready-v8")
        self.act("accounts")
        self.act("provider")
        self.act("start-v8")
        self.act("end-v8")
        visits = self.lab.operations.rounds.clinician_view(ACTOR)
        self.assertEqual([(v.reference, v.status) for v in visits if v.resident == "B8"], [("v8", "seen")])

    def test_coordinate_only_does_not_need_or_gain_scheduling_access(self):
        for grant in self.lab.session.my_accounts():
            self.lab.store.revoke(grant.id)
        self.lab.store.add_login(ACTOR, PRACTICE, "facility", "other-operator", site="B",
                                 evidence="other-site", operations={"coordinate", "roster"})
        self.assertNotIn("Visit readiness", document(self.lab, "sample"))
        self.lab.store.add_login(ACTOR, PRACTICE, "facility", "operator-B", site="B",
                                 evidence="coordinator", operations={"coordinate", "roster"})
        page = document(self.lab, "sample")
        self.assertIn("Visit readiness", page)
        self.assertNotIn("site-B", page)
        for action in ("provider", "site-B"):
            with self.assertRaises(PermissionError):
                self.act(action)
        self.act("readiness")
        self.act("ready-v8")
        self.assertIn("Resident B8 · Ready", document(self.lab, "sample"))
        for action in ("submit", "start-v8"):
            with self.assertRaises(PermissionError):
                self.act(action)

    def test_revocation_during_roster_lookup_does_not_start_contact(self):
        self.act("provider")
        staff = self.lab.access("staff", "conduct_rounds")
        lookup = self.lab.roster.service_start

        def revoke_during_lookup(*args):
            self.lab.store.revoke(staff.id)
            return lookup(*args)

        self.lab.roster.service_start = revoke_during_lookup
        try:
            with self.assertRaises(PermissionError):
                self.act("start-v7")
        finally:
            self.lab.roster.service_start = lookup
        self.act("accounts")
        self.act("readiness")
        rows = self.lab.operations.rounds.facility_view(ACTOR)
        self.assertEqual(next(v.status for v in rows if v.resident == "B7"), "waiting")

    def test_discharge_leaves_other_visits_usable_without_full_closeout(self):
        self.act("provider")
        self.lab.roster.discharge("leave", self.lab.original_period("B", "B8"), at=NOW)
        self.act("start-v7")
        self.act("end-v7")
        page = document(self.lab, "sample")
        self.assertIn("Resident B7 · Seen", page)
        self.assertNotIn("Resident B8", page)
        self.assertNotIn("Close round", page)
        with self.assertRaises(PermissionError):
            self.act("close")

    def test_round_closeout_accounts_for_each_visit_and_preserves_holds(self):
        self.act("provider")
        self.act("skip-v8")
        self.assertNotIn("Reason for B8", document(self.lab, "sample"))
        self.act("start-v7")
        with self.assertRaises(ValueError):
            self.act("close", **{"reason-v8": ["Unavailable"]})
        self.act("end-v7")
        self.assertIn("Reason for B8", document(self.lab, "sample"))
        with self.assertRaises(ValueError):
            self.act("close")
        with self.assertRaises(ValueError):
            self.act("close", **{"reason-v8": ["unexpected"]})
        self.act("close", **{"reason-v8": ["Unavailable"]})
        report = self.lab.operations.rounds.report(ACTOR)
        self.assertEqual((report.seen, report.wrapped, report.holds), (7, 5, 8))
        self.assertEqual([(v.resident, v.owner) for v in report.outstanding],
                         [("B6", "Dr. Lee"), ("B7", "Dr. Lee")])
        self.assertEqual([v.resident for v in report.returned], ["B8"])

    def test_old_round_does_not_follow_a_readmission(self):
        self.act("site-B")
        self.act("readiness")
        self.lab.roster.discharge("leave", self.lab.original_period("B", "B8"), at=NOW)
        self.lab.roster.admit("return", ServicePeriod(PRACTICE, "operator-B", "B", "B8", NOW))
        self.assertNotIn("Resident B8", document(self.lab, "sample"))
        with self.assertRaises(PermissionError):
            self.act("ready-v8")

    def test_withdrawn_follow_up_stays_closed_and_onboarding_removes_the_prospect(self):
        original = self.lab.session.my_accounts()
        self.act("relationships")
        self.act("queue")
        self.act("withdraw")
        self.act("retry")
        page = document(self.lab, "sample")
        self.assertIn("Withdrawn", page)
        self.assertNotIn("Operating profit", page)
        self.act("onboard")
        self.assertIn("Customer · Facility", document(self.lab, "sample"))
        self.assertEqual(self.lab.session.my_accounts(), original)
        self.act("accounts")
        self.act("territories")
        comparison = document(self.lab, "sample")
        self.assertNotIn("Maple House", comparison)
        self.assertIn("Park View", comparison)

    def test_manager_can_compare_a_hire_and_prospects_without_booking(self):
        self.act("territories")
        page = document(self.lab, "sample")
        for term in ("8 h", "38 min short", "$1,320.00", "$420.00", "31.8%"):
            self.assertIn(term, page)
        self.act("hire")
        self.assertIn(">0 h<", document(self.lab, "sample"))
        self.assertFalse(self.lab.booked)
        with self.assertRaises(PermissionError):
            self.act("onboard")

    def test_registration_then_a_group(self):
        self.act("add")
        self.act("register", person=["maya", "nia", "eli", "theo"])
        self.assertEqual(self.lab.patients(), [])
        self.act("review")
        self.assertEqual(len(self.lab.patients()), 4)
        self.act("family")
        self.act("find", person=self.lab.patients())
        self.assertEqual(self.lab.options[0].end - self.lab.options[0].start, 90)
        self.act("book-0")
        self.assertEqual(len({a.reference for a in self.lab.booked}), 4)
        self.act("accounts")
        with self.assertRaises(PermissionError):
            self.act("book-0")

    def test_move_two_children_without_disturbing_parent_or_sibling(self):
        self.act("add")
        self.act("register", person=["maya", "nia", "eli", "theo"])
        self.act("review")
        self.act("family")
        self.act("find", person=self.lab.patients())
        self.act("book-0")
        before = tuple(self.lab.booked)
        self.act("move", person=["nia", "eli"])
        self.assertEqual(tuple(self.lab.booked), before)
        self.assertIn("40 min together", document(self.lab, "sample"))
        self.act("book-0")
        self.assertEqual(len(self.lab.booked), 4)
        for old, current in zip(before, self.lab.booked):
            self.assertEqual(current.reference, old.reference)
            if current.patient in ("nia", "eli"):
                self.assertEqual((current.day - old.day).days, 7)
            else:
                self.assertEqual(old, current)

    def test_no_replacement_retains_the_confirmed_picker_for_a_smaller_move(self):
        family = ["maya", "nia", "eli", "theo"]
        self.act("add")
        self.act("register", person=family)
        self.act("review")
        self.act("family")
        self.act("find", person=family)
        self.act("book-0")
        self.act("move", person=family)
        self.act("book-3")
        self.act("accounts")
        self.act("family")
        self.act("find", person=family)
        self.act("book-0")
        original = self.lab.booked
        self.act("move", person=family)
        self.assertIn("No replacement block fits", document(self.lab, "sample"))
        self.assertEqual(self.lab.booked, original)
        self.act("move", person=["nia"])
        self.act("book-0")
        self.assertNotEqual(self.lab.booked[1].day, original[1].day)
        self.assertEqual(self.lab.booked[0], original[0])

    def test_move_rechecks_the_selected_grants_and_hides_revoked_siblings(self):
        self.act("add")
        family = ["maya", "nia", "eli", "theo"]
        self.act("register", person=family)
        self.act("review")
        self.act("family")
        self.act("find", person=family)
        self.act("book-0")
        grants = {g.subject: g.id for g in self.lab.session.my_accounts()}
        self.lab.store.revoke(grants["theo"])
        self.act("move", person=["nia"])
        self.act("book-0")
        html = document(self.lab, "sample")
        self.assertIn("3 appointments confirmed", html)
        self.assertNotIn("Theo Lane", html)
        self.act("move", person=["eli"])
        before = self.lab.booked
        self.lab.store.revoke(grants["eli"])
        with self.assertRaises(PermissionError):
            self.act("book-0")
        self.assertEqual(before, self.lab.booked)

    def test_transfer_closes_old_access_and_keeps_old_request_out_of_new_site(self):
        self.act("site-A")
        self.act("submit", resident=["A4"])
        with self.assertRaises(PermissionError):
            self.act("transfer")
        self.act("accounts")
        self.act("planner")
        self.act("transfer")
        self.assertIn("1 request held for review", document(self.lab, "sample"))
        self.assertEqual(len(self.lab.routes().best.scheduled), 7)
        self.act("accounts")
        self.act("site-A")
        self.assertNotIn("Resident A4", document(self.lab, "sample"))
        with self.assertRaises(PermissionError):
            self.act("submit", resident=["A4"])
        self.act("accounts")
        self.act("site-B")
        self.assertIn("Resident A4", document(self.lab, "sample"))
        self.assertEqual(len(self.lab.requests("B")), 2)
        self.act("submit", resident=["A4"])
        self.assertEqual(len(self.lab.requests("B")), 3)

    def test_returning_resident_needs_a_new_request_after_transfer_or_discharge(self):
        for transfer in (True, False):
            with self.subTest(transfer=transfer):
                self.lab = Lab()
                self.act("login")
                self.act("signin")
                self.act("site-A")
                self.act("submit", resident=["A4"])
                original = self.lab.original_period("A", "A4")
                roster = self.lab.roster
                later = NOW + timedelta(days=2)
                if transfer:
                    west = roster.transfer("to-B", original, "operator-B", "B", at=NOW)
                    roster.transfer("to-A", west, "operator-A", "A", at=later)
                else:
                    roster.discharge("leave", original, at=NOW)
                    roster.admit("return", ServicePeriod(PRACTICE, "operator-A", "A", "A4", later))
                self.lab.now = later
                self.assertEqual(len(self.lab.requests("A")), 3)
                self.act("accounts")
                self.act("planner")
                self.assertEqual(len(self.lab.requests("A")), 3)
                self.act("accounts")
                self.act("site-A")
                self.act("submit", resident=["A4"])
                self.assertEqual(len(self.lab.requests("A")), 4)

    def test_provider_comparison_protects_eligibility_and_resource_capacity(self):
        self.act("site-B")
        with self.assertRaises(PermissionError):
            self.act("team")
        self.act("accounts")
        self.act("planner")
        self.act("team")
        self.assertIn("9 of 9 visits fit", document(self.lab, "sample"))
        cases = (("callout", 4, "1 available"), ("shared", 7, "No simultaneous provider"),
                 ("solo", 7, "Provider cap reached"))
        for constraint, count, reason in cases:
            self.act("compare", constraint=[constraint])
            html = document(self.lab, "sample")
            self.assertIn(f"{count} of 9 visits fit", html)
            self.assertIn(reason, html)
        self.act("back")
        self.assertEqual(len(self.lab.routes().best.scheduled), 7)

    def test_selected_patient_is_rechecked(self):
        self.act("add")
        self.act("register", person=["nia", "eli"])
        self.act("review")
        self.act("family")
        self.act("find", person=["nia", "eli"])
        self.lab.store.revoke(next(g.id for g in self.lab.session.my_accounts() if g.subject == "eli"))
        with self.assertRaises(PermissionError):
            self.act("book-0")
        self.assertFalse(self.lab.booked)

    def test_view_only_patient_is_linked_but_cannot_block_another_patient(self):
        self.act("add")
        self.act("register", person=["nia", "eli"])
        for subject, rights in (("nia", {"view"}), ("eli", {"schedule"})):
            self.lab.store.approve_patient(self.lab.pending.pop(subject), subject,
                                           evidence="verified-" + subject, operations=rights)
        self.act("accounts")
        self.assertIn(NIA, document(self.lab, "example"))
        self.assertNotIn("nia", self.lab.unregistered())
        self.act("family")
        html = document(self.lab, "example")
        self.assertNotIn(NIA, html)
        self.assertIn("Eli Lane", html)
        self.act("find", person=["eli"])
        self.act("book-0")
        self.assertEqual(len(self.lab.booked), 1)

    def test_new_review_after_revocation_requires_fresh_evidence(self):
        self.act("add")
        self.act("register", person=["nia"])
        self.act("review")
        prior = next(g for g in self.lab.session.my_accounts() if g.subject == "nia")
        self.lab.store.revoke(prior.id)
        self.act("add")
        self.act("register", person=["nia"])
        self.assertEqual(self.lab.patients(), [])
        self.act("review")
        current = next(g for g in self.lab.session.my_accounts() if g.subject == "nia")
        self.assertNotEqual(current.id, prior.id)

    def test_scheduler_without_management_access_can_only_model_capacity(self):
        staff = next(g for g in self.lab.session.my_accounts() if g.kind == "staff")
        self.lab.store.revoke(staff.id)
        self.lab.store.add_login(ACTOR, PRACTICE, "staff", staff.subject,
                                 evidence="schedule-only", operations={"schedule"})
        self.act("planner")
        fields = dict(start=["office"], end=["home"], minutes=["150"])
        with self.assertRaises(PermissionError):
            self.act("recalculate", margin=["35"], **fields)
        self.assertEqual((self.lab.minutes, self.lab.margin), (180, 25))
        self.act("recalculate", **fields)
        html = document(self.lab, "example")
        self.assertIn("Visits that fit", html)
        with self.assertRaises(PermissionError):
            self.act("week")
        for term in ("$", "Target margin", "Reserved cost", "Projected profit", "Rebalance week"):
            self.assertNotIn(term, html)

    def test_distinct_requests_for_one_resident_survive_roster_and_route(self):
        self.act("site-A")
        self.lab.schedule.add_to_rounds(ACTOR, "A", [groups.Need("A1", "follow-up", 25)])
        html = document(self.lab, "example")
        self.assertIn("4 requests", html)
        self.assertIn("70 estimated minutes", html)
        self.assertIn("25 min", html)
        self.act("accounts")
        self.act("planner")
        plan = self.lab.routes().best
        self.assertEqual(len(set(plan.scheduled + plan.pending)), 8)
        self.assertIn("Suggested order", document(self.lab, "example"))

    def test_facility_changes_demand_but_not_the_schedule(self):
        self.act("site-A")
        with self.assertRaises(PermissionError):
            self.act("submit", resident=["B1"])
        self.act("submit", resident=["A4"])
        self.act("submit", resident=["A4"])
        self.assertEqual(len(self.lab.requests("A")), 4)
        with self.assertRaises(PermissionError):
            self.lab.routes()
        self.act("accounts")
        self.act("planner")
        plan = self.lab.routes().best
        self.assertEqual(len(plan.scheduled) + len(plan.pending), 8)
        self.assertTrue(plan.pending)
        self.assertFalse(self.lab.booked)

    def test_unknown_visit_duration_remains_pending_even_in_a_long_window(self):
        self.act("site-A")
        self.act("submit", resident=["A5"])
        self.act("accounts")
        self.act("planner")
        self.act("recalculate", start=["home"], end=["office"], minutes=["240"], margin=["25"])
        result = self.lab.routes()
        self.assertEqual(result.best.pending, ("A5",))
        self.assertEqual(result.reasons["A5"], "Duration needs review")
        self.assertGreater(result.best.remaining_minutes, 0)

    def test_planning_does_not_publish_or_unlock_a_site(self):
        self.act("planner")
        result = self.lab.routes()
        self.assertEqual((result.baseline.drive_minutes, result.best.drive_minutes), (65, 45))
        self.assertEqual(len(result.best.scheduled), 7)
        with self.assertRaises(PermissionError):
            self.act("submit", resident=["A4"])
        self.act("accounts")
        self.act("site-B")
        with self.assertRaises(PermissionError):
            self.lab.requests("A")
        self.assertEqual(len(self.lab.requests("B")), 2)
