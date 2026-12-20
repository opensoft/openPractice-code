"""Synthetic family reminders and independent per-appointment check-in."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import date
from unittest import TestCase

from open_practice.family_coordination import FamilyCoordination, Permissions
from open_practice.group_scheduling import GroupSchedule, Visit, Window


DAY = date(2027, 1, 4)
NEXT = date(2027, 1, 11)
FULL = Permissions(ready=True, intake_complete=True, check_in=True, disclose=True, destination="home")


class CoordinationTests(TestCase):
    def setUp(self):
        self.schedule = GroupSchedule(
            "practice", authorize=lambda *args: True,
            windows=lambda: [Window(day, "office", "doc", 540, 585) for day in (DAY, NEXT)],
        )
        visits = [Visit(patient, 15) for patient in ("parent", "child", "sibling")]
        block, = self.schedule.family_options("parent", "office", visits, day=DAY)
        self.family = self.schedule.confirm("parent", block, "booking")
        self.parent, self.child, self.sibling = self.family
        self.current = {v.reference: v for v in self.family}
        self.permissions = {("parent", "practice", v.patient): FULL for v in self.family}
        self.coord = self.coordinator()

    def coordinator(self, practice="practice", permissions=None):
        def access(actor, scope, visit):
            return self.permissions.get((actor, scope, visit.patient))

        return FamilyCoordination(practice, current=self.current.get, permissions=permissions or access)

    def test_preview_retains_selected_order_and_never_expands_to_hidden_sibling(self):
        del self.permissions["parent", "practice", "sibling"]
        selected = (self.child, self.parent)
        result = self.coord.reminder("parent", selected)
        self.assertTrue(result.combined)
        self.assertEqual(result.destination, "home")
        self.assertEqual(result.references, tuple(v.reference for v in selected))
        self.assertEqual(self.coord.reminder("parent", selected), result)
        with self.assertRaises(PermissionError):
            self.coord.reminder("parent", self.family)
        self.assertEqual(self.coord.status("parent", self.child), "ready")

    def test_no_disclosure_or_different_unapproved_destination_blocks_entire_preview(self):
        for changes in ({"disclose": False}, {"destination": None}, {"destination": "other"}):
            self.permissions["parent", "practice", "child"] = replace(FULL, **changes)
            result = self.coord.reminder("parent", self.family)
            self.assertEqual((result.combined, result.destination, result.references), (False, None, ()))
            self.assertNotIn(self.child.reference, result.reason)
            self.assertNotIn("other", result.reason)
        self.assertEqual(self.coord.check_in("parent", self.child), "checked_in")

    def test_single_visit_duplicate_and_mixed_group_cannot_create_combined_preview(self):
        self.assertFalse(self.coord.reminder("parent", (self.child,)).combined)
        with self.assertRaises(ValueError):
            self.coord.reminder("parent", ())
        with self.assertRaises(ValueError):
            self.coord.reminder("parent", (self.child, self.child))
        other = replace(self.sibling, group="separate")
        self.current[other.reference] = other
        with self.assertRaises(ValueError):
            self.coord.reminder("parent", (self.child, other))

    def test_independent_check_in_requires_intake_readiness_and_current_permission(self):
        self.permissions["parent", "practice", "child"] = replace(FULL, intake_complete=False)
        self.permissions["parent", "practice", "sibling"] = replace(FULL, ready=False)
        statuses = [self.coord.check_in("parent", visit) for visit in self.family]
        self.assertEqual(statuses, ["checked_in", "intake_required", "not_ready"])
        self.permissions["parent", "practice", "child"] = replace(FULL, check_in=False)
        self.assertEqual(self.coord.check_in("parent", self.child), "restricted")
        self.assertTrue(self.coord.reminder("parent", self.family).combined)
        self.permissions["parent", "practice", "child"] = FULL
        self.assertEqual(self.coord.status("parent", self.child), "ready")
        self.assertEqual(self.coord.check_in("parent", self.child), "checked_in")
        self.assertEqual(self.coord.status("parent", self.sibling), "not_ready")
        self.assertEqual(tuple(self.current.values()), self.family)

    def test_retries_share_one_current_check_in_and_recheck_authority(self):
        with ThreadPoolExecutor(max_workers=4) as pool:
            outcomes = list(pool.map(lambda _: self.coord.check_in("parent", self.child), range(8)))
        self.assertEqual(outcomes, ["checked_in"] * 8)
        self.assertEqual(self.coord.status("parent", self.parent), "ready")
        self.permissions["parent", "practice", "child"] = replace(FULL, check_in=False)
        self.assertEqual(self.coord.check_in("parent", self.child), "restricted")
        del self.permissions["parent", "practice", "child"]
        with self.assertRaises(PermissionError):
            self.coord.check_in("parent", self.child)
        with self.assertRaises(PermissionError):
            self.coord.status("other", self.parent)
        other = self.coordinator("other-practice")
        with self.assertRaises(PermissionError):
            other.reminder("parent", self.family)

    def test_moved_visit_requires_new_check_in_and_cancelled_visit_never_qualifies(self):
        self.coord.check_in("parent", self.child)
        proposal = self.schedule.move_options("parent", [self.child.reference], day=NEXT)[0]
        moved, = self.schedule.confirm("parent", proposal, "move")
        self.current[moved.reference] = moved
        with self.assertRaises(PermissionError):
            self.coord.check_in("parent", self.child)
        with self.assertRaises(PermissionError):
            self.coord.reminder("parent", self.family)
        self.assertEqual(self.coord.status("parent", moved), "ready")
        self.assertEqual(self.coord.check_in("parent", moved), "checked_in")
        cancelled = self.schedule.cancel("parent", moved.reference)
        self.current[moved.reference] = cancelled
        for visit in (moved, cancelled):
            with self.assertRaises(PermissionError):
                self.coord.check_in("parent", visit)
        self.assertTrue(self.coord.reminder("parent", (self.parent, self.sibling)).combined)

    def test_grant_change_during_last_member_lookup_prevents_preview(self):
        def permissions(actor, practice, visit):
            if visit == self.sibling:
                self.permissions[actor, practice, "child"] = replace(FULL, disclose=False)
            return self.permissions[actor, practice, visit.patient]

        coord = self.coordinator(permissions=permissions)
        with self.assertRaises(PermissionError):
            coord.reminder("parent", self.family)

    def test_changed_booking_during_permission_lookup_aborts_check_in(self):
        def permissions(actor, practice, visit):
            self.current[visit.reference] = replace(visit, revision=visit.revision + 1)
            return FULL

        coord = self.coordinator(permissions=permissions)
        with self.assertRaises(PermissionError):
            coord.check_in("parent", self.child)

    def test_permission_change_during_final_calendar_check_stops_both_actions(self):
        for visits in ((self.child,), (self.child, self.parent)):
            reads = 0
            rights = FULL

            def current(reference):
                nonlocal reads, rights
                reads += 1
                if reads == 3 * len(visits):
                    rights = replace(FULL, check_in=False, disclose=False)
                return self.current[reference]

            coord = FamilyCoordination("practice", current=current, permissions=lambda *_: rights)
            if len(visits) == 1:
                with self.assertRaises(PermissionError):
                    coord.check_in("parent", self.child)
                rights = FULL
                self.assertEqual(coord.status("parent", self.child), "ready")
            else:
                with self.assertRaises(PermissionError):
                    coord.reminder("parent", visits)

    def test_default_deny_and_strict_flags(self):
        self.permissions["parent", "practice", "child"] = Permissions()
        self.assertEqual(self.coord.check_in("parent", self.child), "restricted")
        self.assertFalse(self.coord.reminder("parent", self.family).combined)
        with self.assertRaises(ValueError):
            Permissions(check_in=1)
        with self.assertRaises(ValueError):
            Permissions(destination=" ")
