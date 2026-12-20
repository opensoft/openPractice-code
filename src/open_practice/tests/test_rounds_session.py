"""Synthetic site round with independent clinician and coordinator permissions."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, replace
from threading import Barrier
from unittest import TestCase

from open_practice.rounds_session import RoundsSession, Visit


def fixture():
    wrapped = [Visit(f"v{i}", f"A{i}", "wrapped") for i in range(1, 6)]
    return (*wrapped, Visit("v6", "A6", "seen"), Visit("v7", "A7"), Visit("v8", "A8", ready=False))


class RoundsSessionTests(TestCase):
    def setUp(self):
        self.visits = fixture()
        self.grants = {
            (actor, "practice", "site", role, v.resident)
            for actor, role in (("nurse", "facility"), ("doc", "clinician"))
            for v in self.visits
        }
        self.session = self.make(self.visits)

    def make(self, visits, practice="practice", site="site"):
        return RoundsSession(practice, site, visits, authorize=lambda *scope: scope in self.grants)

    def finish_seven(self):
        self.session.skip("doc", "v8")
        self.session.start("doc", "v7")
        self.session.end("doc", "v7")

    def test_seven_seen_five_wrapped_two_assigned_one_returned_with_all_holds(self):
        self.finish_seven()
        missed = {"v8": "Unavailable"}
        report = self.session.close("doc", owner="Dr. Lee", missed=missed)
        self.assertEqual((report.total, report.seen, report.wrapped, report.holds), (8, 7, 5, 8))
        self.assertEqual([(v.reference, v.owner) for v in report.outstanding],
                         [("v6", "Dr. Lee"), ("v7", "Dr. Lee")])
        self.assertEqual(report.returned, (replace(self.visits[-1], status="queued", reason="Unavailable"),))
        self.assertEqual(self.session.report("doc"), report)
        self.assertEqual(self.session.close("doc", owner="Dr. Lee", missed=missed), report)
        with self.assertRaises(ValueError):
            self.session.close("doc", owner="Another", missed=missed)
        with self.assertRaises(ValueError):
            self.session.wrap("doc", "v6")
        self.assertEqual(len(self.session.clinician_view("doc")), 8)

    def test_nurse_readies_skipped_resident_for_same_appointment_after_other_contact(self):
        self.session.set_ready("nurse", "v7", False)
        self.session.skip("doc", "v7")
        with self.assertRaises(ValueError):
            self.session.start("doc", "v7")
        self.session.set_ready("nurse", "v8", True)
        self.session.start("doc", "v8")
        self.session.set_ready("nurse", "v7", True)
        with self.assertRaises(ValueError):
            self.session.start("doc", "v7")
        self.session.end("doc", "v8")
        self.session.start("doc", "v7")
        self.session.end("doc", "v7")
        self.session.wrap("doc", "v7")
        with self.assertRaises(ValueError):
            self.session.start("doc", "v7")
        actual = self.session.clinician_view("doc")
        self.assertEqual([v.reference for v in actual], [v.reference for v in self.visits])
        self.assertEqual((actual[6].status, actual[7].status), ("wrapped", "seen"))
        report = self.session.close("doc", owner="Dr. Lee", missed={})
        self.assertEqual((report.seen, report.wrapped, report.holds), (8, 6, 8))

    def test_facility_reads_progress_only_and_cannot_act_as_clinician(self):
        self.finish_seven()
        self.session.close("doc", owner="Dr. Lee", missed={"v8": "Private reason"})
        rows = self.session.facility_view("nurse")
        self.assertEqual([v.status for v in rows], ["seen"] * 7 + ["queued"])
        for row in rows:
            self.assertEqual(set(asdict(row)), {"reference", "resident", "status", "ready"})
        for action in (self.session.start, self.session.end, self.session.wrap, self.session.skip):
            with self.assertRaises(PermissionError):
                action("nurse", "v7")
        with self.assertRaises(PermissionError):
            self.session.report("nurse")
        with self.assertRaises(PermissionError):
            self.session.close("nurse", owner="nurse", missed={})
        with self.assertRaises(PermissionError):
            self.session.set_ready("doc", "v7", False)

    def test_closeout_is_atomic_for_active_waiting_unassigned_or_unexplained_visits(self):
        self.session.start("doc", "v7")
        with self.assertRaises(ValueError):
            self.session.close("doc", owner="doc", missed={})
        self.session.end("doc", "v7")
        with self.assertRaises(ValueError):
            self.session.close("doc", owner="doc", missed={"v8": "Unavailable"})
        self.session.skip("doc", "v8")
        original = self.session.clinician_view("doc")
        for owner, reasons in (("", {"v8": "Away"}), ("doc", {}), ("doc", {"v8": " "}),
                               ("doc", {"v8": "Away", "v1": "Other"})):
            with self.assertRaises(ValueError):
                self.session.close("doc", owner=owner, missed=reasons)
            self.assertEqual(self.session.clinician_view("doc"), original)
            self.assertIsNone(self.session.report("doc"))

    def test_each_read_and_action_rechecks_practice_site_resident_and_current_grant(self):
        for other in (self.make(self.visits, practice="other"), self.make(self.visits, site="other")):
            with self.assertRaises(PermissionError):
                other.clinician_view("doc")
            with self.assertRaises(PermissionError):
                other.set_ready("nurse", "v7", False)
        self.grants.remove(("nurse", "practice", "site", "facility", "A7"))
        self.assertNotIn("A7", [v.resident for v in self.session.facility_view("nurse")])
        with self.assertRaises(PermissionError):
            self.session.set_ready("nurse", "v7", False)
        with self.assertRaises(PermissionError):
            self.session.start("doc", "unknown")
        self.finish_seven()
        self.grants.remove(("doc", "practice", "site", "clinician", "A7"))
        with self.assertRaises(PermissionError):
            self.session.close("doc", owner="doc", missed={"v8": "Away"})
        with self.assertRaises(PermissionError):
            self.session.wrap("doc", "v7")

    def test_access_change_during_closeout_does_not_assign_or_return_stale_visits(self):
        previous = ("doc", "practice", "site", "clinician", "A6")

        def refresh(*scope):
            if scope[-1] == "A7":
                self.grants.discard(previous)
            return scope in self.grants

        visits = (self.visits[5], replace(self.visits[6], status="seen"))
        session = RoundsSession("practice", "site", visits, authorize=refresh)
        with self.assertRaises(PermissionError):
            session.close("doc", owner="doc", missed={})
        self.grants.add(previous)
        worklist = session.clinician_worklist("doc")
        self.assertEqual(worklist.visits, (visits[1],))
        self.assertFalse(worklist.can_close)

    def test_contact_is_paused_until_attending_access_returns(self):
        grant = ("doc", "practice", "site", "clinician", "A7")
        self.grants.add(("other", *grant[1:]))
        self.session.start("doc", "v7")
        self.grants.remove(grant)
        for actor in ("doc", "other"):
            state = self.session.clinician_worklist(actor)
            self.assertTrue(state.busy)
            self.assertFalse(state.can_end)
            self.assertFalse(state.can_close)
        self.grants.add(grant)
        self.assertTrue(self.session.clinician_worklist("doc").can_end)
        self.session.end("doc", "v7")
        self.assertFalse(self.session.clinician_worklist("doc").busy)

    def test_contact_requires_current_attending_clinician_and_freezes_availability(self):
        self.session.start("doc", "v7")
        self.grants.add(("other", "practice", "site", "clinician", "A7"))
        with self.assertRaises(PermissionError):
            self.session.end("other", "v7")
        with self.assertRaises(ValueError):
            self.session.set_ready("nurse", "v7", False)
        self.grants.remove(("doc", "practice", "site", "clinician", "A7"))
        with self.assertRaises(PermissionError):
            self.session.end("doc", "v7")

    def test_concurrent_contact_starts_can_only_open_one_visit(self):
        self.session.set_ready("nurse", "v8", True)
        barrier = Barrier(2)

        def start(ref):
            barrier.wait(timeout=5)
            try:
                self.session.start("doc", ref)
                return True
            except ValueError:
                return False

        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertEqual(sum(pool.map(start, ("v7", "v8"))), 1)
        self.assertEqual(sum(v.status == "in_contact" for v in self.session.clinician_view("doc")), 1)

    def test_invalid_initial_states_and_non_boolean_flags_fail_closed(self):
        first = self.visits[0]
        for invalid in ((), (first, first), (replace(first, status="in_contact"),),
                        (replace(first, billing_hold=0),), (replace(first, ready="yes"),)):
            with self.assertRaises(ValueError):
                self.make(invalid)
        with self.assertRaises(ValueError):
            self.session.set_ready("nurse", "v7", 1)
        session = self.make([replace(first, billing_hold=False)])
        self.assertEqual(session.close("doc", owner="", missed={}).holds, 0)
