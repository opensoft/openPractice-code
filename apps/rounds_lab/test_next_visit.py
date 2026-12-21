"""Current clinic appointments and staff-only driving details in the local lab."""
from datetime import timedelta
from itertools import product
from unittest import TestCase
from unittest.mock import patch

from lab import Lab, NEXT_DAY, PRACTICE, SITES, TRAVEL, sim
from open_practice.patient_portal.accounts import Member
from test_family_clinic import AFTERNOON, FAMILY, FIRST
from views import document

NEXT_NIA = "next-nia"
EMPTY = "No upcoming appointments"
NIA_BUTTON = "Next visit for Nia"
WILLOW = "site-A"
DRIVES = "Drive times"


class NextVisitTests(TestCase):
    def setUp(self):
        self.lab = Lab()
        for action in ("login", "signin", "add", "register"):
            self.lab.act(action, {"person": FAMILY})

    def act(self, action, **fields):
        self.lab.act(action, fields)

    def switch(self, role):
        self.act("accounts")
        self.act(role)

    def page(self):
        return document(self.lab, "test")

    def book(self, people, **prefs):
        self.switch("family")
        self.act("find", person=people, **prefs)
        self.act(FIRST)
        return self.lab.visible_bookings()

    def test_next_is_per_person_across_bookings_in_any_order(self):
        self.act("review")
        self.assertIn(NIA_BUTTON, self.page())
        self.act(NEXT_NIA)
        self.assertIn(EMPTY, self.page())
        later, = self.book(["nia"], **AFTERNOON)
        earlier, = self.book(["nia"])
        self.book(["eli"])
        self.switch(NEXT_NIA)
        page = self.page()
        for visible in ("Nia Lane", "Monday, January 04, 2027", "9:00 AM – 9:20 AM UTC",
                        "Dr. Rivera", "Cedar Grove clinic", "Confirmed"):
            self.assertIn(visible, page)
        for hidden in ("Eli Lane", "Maya Lane", "Dr. Lee", "Willow Court", earlier.reference, later.reference):
            self.assertNotIn(hidden, page)
        self.lab.now += timedelta(hours=1)
        self.assertIn("Dr. Rivera", self.page())
        self.lab.now += timedelta(seconds=1)
        self.assertIn("Dr. Lee", self.page())
        self.lab.schedule.cancel(self.lab.actor, later.reference)
        self.assertIn(EMPTY, self.page())

    def test_move_two_cancel_one_then_switch_through_both_workplace_roles(self):
        self.act("review")
        original = self.book(FAMILY)
        self.act("move", person=["nia", "eli"])
        self.act(FIRST)
        self.lab.schedule.cancel(self.lab.actor, original[2].reference)
        self.switch("planner")
        self.assertIn(DRIVES, self.page())
        self.switch(WILLOW)
        self.assertNotIn(DRIVES, self.page())
        self.switch("family")
        self.act("latest")
        visible = self.lab.visible_bookings()
        self.assertEqual([v.reference for v in visible], [original[i].reference for i in (0, 1, 3)])
        self.assertEqual((visible[0], visible[2]), (original[0], original[3]))
        self.assertEqual(visible[1].day, NEXT_DAY)
        self.act("prepare")
        with self.assertRaises(PermissionError):
            self.act("arrive-eli")
        self.switch(NEXT_NIA)
        self.assertIn("Monday, January 11, 2027", self.page())
        self.assertNotIn(DRIVES, self.page())
        self.switch("next-eli")
        self.assertIn(EMPTY, self.page())

    def test_withdrawal_on_final_read_and_reissue_hide_original_visit(self):
        self.act("review")
        self.book(["nia"])
        self.switch(NEXT_NIA)
        old = self.lab.access("patient")
        read = self.lab.schedule.patient_appointments

        def withdraw(*args):
            result = read(*args)
            self.lab.store.revoke(old.id)
            return result

        with patch.object(self.lab.schedule, "patient_appointments", withdraw), self.assertRaises(PermissionError):
            self.page()
        self.act("accounts")
        self.assertNotIn(NIA_BUTTON, self.page())
        with self.assertRaises(PermissionError):
            self.act(NEXT_NIA)
        receipt, = self.lab.session.register_family(PRACTICE, "again", [Member("nia", "dependent")])
        self.lab.store.approve_patient(receipt, "nia", evidence="new", operations={"view", "schedule"})
        self.act(NEXT_NIA)
        self.assertIn(EMPTY, self.page())

    def test_cancellation_before_calendar_snapshot_shows_the_later_visit(self):
        self.act("review")
        early, = self.book(["nia"])
        self.book(["nia"], **AFTERNOON)
        self.switch(NEXT_NIA)
        read = self.lab.schedule.patient_appointments

        def cancel_before_read(*args):
            self.lab.schedule.cancel(self.lab.actor, early.reference)
            return read(*args)

        with patch.object(self.lab.schedule, "patient_appointments", cancel_before_read):
            self.assertIn("Dr. Lee", self.page())

    def test_both_patient_permissions_are_required(self):
        for ref, ops in (("nia", {"schedule"}), ("eli", {"view"})):
            self.lab.store.approve_patient(self.lab.pending[ref], ref, evidence=ref, operations=ops)
        self.act("accounts")
        self.assertNotIn("Next visit for", self.page())
        for action in (NEXT_NIA, "next-eli", "next-maya", "next-A1"):
            with self.assertRaises(PermissionError):
                self.act(action)

    def test_switch_during_calculation_withholds_the_route(self):
        self.switch("planner")
        simulate = sim.simulate

        def change_role(*args, **kwargs):
            result = simulate(*args, **kwargs)
            self.switch(WILLOW)
            return result

        with patch.object(sim, "simulate", change_role), self.assertRaises(PermissionError):
            self.lab.route_preview()

    def test_withdrawal_during_calculation_withholds_even_an_infeasible_route(self):
        self.switch("planner")
        self.lab.minutes = 30
        grant = self.lab.access("staff")
        simulate = sim.simulate

        def withdraw(*args, **kwargs):
            result = simulate(*args, **kwargs)
            self.assertIsNone(result.best)
            self.lab.store.revoke(grant.id)
            return result

        with patch.object(sim, "simulate", withdraw), self.assertRaises(PermissionError):
            self.lab.route_preview()

    def test_directed_drives_reconcile_with_accepted_estimates_and_trip_totals(self):
        self.switch("planner")
        for start, end, learned in product(("home", "office"), ("home", "office"), (False, True)):
            with self.subTest(start=start, end=end, learned=learned):
                self.lab.use_history = learned
                self.act("recalculate", start=[start], end=[end], minutes=["180"])
                result, legs = self.lab.route_preview()
                self.assertEqual(len(legs), 4)
                self.assertEqual([leg[0] for leg in legs], [start, *result.best.order])
                self.assertEqual([leg[1] for leg in legs], [*result.best.order, end])
                self.assertEqual(sum(leg[2] for leg in legs), result.best.drive_minutes)
                page = self.page()
                for a, b, minutes in legs:
                    expected = 15 if learned and (a, b) == ("home", "A") else TRAVEL[a, b]
                    self.assertEqual(minutes, expected)
                    label = f"{SITES.get(a, a.title())} → {SITES.get(b, b.title())}"
                    self.assertIn(f"{label}</span><b>{expected} min", page)
        self.lab.minutes = 30
        self.assertNotIn(DRIVES, self.page())
        self.switch(WILLOW)
        with self.assertRaises(PermissionError):
            self.lab.route_preview()
