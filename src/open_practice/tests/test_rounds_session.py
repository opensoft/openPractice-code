"""Synthetic site round with independent clinician and coordinator permissions."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import FrozenInstanceError, asdict, replace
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

    def confirmed(self, readiness):
        return RoundsSession("practice", "site", self.visits, readiness=readiness,
                             authorize=lambda *scope: scope in self.grants)

    def test_external_readiness_allows_skip_other_visit_then_return_to_same_booking(self):
        source = {"v7": False, "v8": True}
        session = self.confirmed(source.get)
        self.assertEqual([v.ready for v in session.facility_view("nurse")[-2:]], [False, True])
        self.assertEqual([v.ready for v in session.clinician_view("doc")[-2:]], [False, True])
        session.skip("doc", "v7")
        self.assertEqual(session.progress("v7"), "skipped")
        session.start("doc", "v8")
        self.assertEqual(session.progress("v8"), "in_contact")
        source.update(v7=True, v8=False)
        visits = session.clinician_worklist("doc").visits
        self.assertTrue(visits[6].ready)
        self.assertTrue(visits[7].ready)
        session.end("doc", "v8")
        session.start("doc", "v7")
        session.end("doc", "v7")
        session.wrap("doc", "v7")
        self.assertEqual(session.progress("v7"), "wrapped")
        self.assertEqual(session.facility_view("nurse")[6].status, "seen")
        report = session.close("doc", owner="Dr. Lee", missed={})
        self.assertEqual((report.total, report.seen, report.wrapped, report.holds), (8, 8, 6, 8))
        self.assertEqual([v.reference for v in report.outstanding], ["v6", "v8"])
        self.assertEqual(session.progress("v8"), "seen")

    def test_external_readiness_is_required_at_contact_and_cannot_be_set_locally(self):
        source = {"v7": True}
        session = self.confirmed(source.get)
        self.assertTrue(session.clinician_worklist("doc").visits[6].ready)
        for invalid in (None, False, 1, "ready"):
            source["v7"] = invalid
            with self.assertRaises(ValueError):
                session.start("doc", "v7")
            self.assertFalse(session.facility_view("nurse")[6].ready)
            self.assertFalse(session.clinician_worklist("doc").busy)
        with self.assertRaises(PermissionError):
            session.set_ready("nurse", "v7", True)
        self.assertEqual(session.progress("v7"), "waiting")
        session.skip("doc", "v7")
        with self.assertRaises(PermissionError):
            session.set_ready("nurse", "v7", True)
        with self.assertRaises(ValueError):
            session.start("doc", "v7")
        self.assertEqual(session.progress("v7"), "skipped")

    def test_revocation_during_readiness_refresh_does_not_open_contact_or_take_clinician(self):
        grant = ("doc", "practice", "site", "clinician", "A7")

        def refresh(ref):
            if ref == "v7":
                self.grants.discard(grant)
            return True

        session = self.confirmed(refresh)
        with self.assertRaises(PermissionError):
            session.start("doc", "v7")
        self.assertEqual(session.progress("v7"), "waiting")
        self.assertFalse(session.clinician_worklist("doc").busy)
        session.start("doc", "v8")
        self.assertEqual(session.progress("v8"), "in_contact")

    def test_views_filter_revoked_grants_after_lookups_and_never_query_hidden_or_finished_visits(self):
        reads = []

        def refresh(ref):
            reads.append(ref)
            if ref == "v8":
                self.grants.discard(("doc", "practice", "site", "clinician", "A7"))
                self.grants.discard(("nurse", "practice", "site", "facility", "A7"))
            return True

        session = self.confirmed(refresh)
        self.assertNotIn("A7", [v.resident for v in session.clinician_view("doc")])
        self.assertNotIn("A7", [v.resident for v in session.facility_view("nurse")])
        self.assertEqual(reads, ["v7", "v8", "v8"])

    def test_progress_returns_only_status_without_access_or_readiness_callbacks(self):
        def unexpected(*args):
            self.fail("Progress lookup must not invoke a callback.")

        session = RoundsSession("practice", "site", self.visits, authorize=unexpected, readiness=unexpected)
        self.assertEqual(session.progress("v7"), "waiting")
        with self.assertRaises(PermissionError):
            session.progress("unknown")

    def test_closeout_keeps_current_unavailability_holds_and_reason_separate_from_progress(self):
        session = self.confirmed({"v7": False, "v8": True}.get)
        session.skip("doc", "v7")
        session.start("doc", "v8")
        session.end("doc", "v8")
        report = session.close("doc", owner="Dr. Lee", missed={"v7": "Unavailable"})
        self.assertEqual((report.seen, report.wrapped, report.holds), (7, 5, 8))
        self.assertFalse(report.returned[0].ready)
        self.assertEqual(report.returned[0].reason, "Unavailable")
        self.assertEqual(session.progress("v7"), "queued")
        self.grants.remove(("doc", "practice", "site", "clinician", "A7"))
        with self.assertRaises(PermissionError):
            session.clinician_worklist("doc")

    def finish_seven(self):
        self.session.skip("doc", "v8")
        self.session.start("doc", "v7")
        self.session.end("doc", "v7")

    def review(self):
        return self.session.review_close("doc", owner="Dr. Lee", missed={"v8": "Unavailable"})

    def test_preview_does_not_assign_or_return_until_confirmation_and_preserves_holds(self):
        self.finish_seven()
        before = self.session.clinician_view("doc")
        reasons = {"v8": "Unavailable"}
        review = self.session.review_close("doc", owner="Dr. Lee", missed=reasons)
        reasons["v8"] = "Changed after review"
        self.assertEqual(self.session.clinician_view("doc"), before)
        self.assertIsNone(self.session.report("doc"))
        self.assertEqual(self.session.progress("v8"), "skipped")
        report = review.report
        self.assertEqual((report.total, report.seen, report.wrapped, report.holds), (8, 7, 5, 8))
        self.assertEqual([(v.reference, v.owner) for v in report.outstanding],
                         [("v6", "Dr. Lee"), ("v7", "Dr. Lee")])
        self.assertEqual(report.returned[0].reason, "Unavailable")
        with self.assertRaises(FrozenInstanceError):
            review.report = report
        self.session.set_ready("nurse", "v8", False)
        confirmed = self.session.confirm_close("doc", review)
        self.assertEqual(confirmed, report)
        self.assertIs(self.session.confirm_close("doc", review), confirmed)
        self.assertIs(self.session.close("doc", owner="Dr. Lee", missed={"v8": "Unavailable"}), confirmed)
        self.assertEqual(self.session.progress("v8"), "queued")
        with self.assertRaises(ValueError):
            self.review()

    def test_review_enforces_the_same_contact_wrap_owner_and_missed_visit_rules(self):
        with self.assertRaises(ValueError):
            self.review()
        self.session.skip("doc", "v8")
        self.session.start("doc", "v7")
        with self.assertRaises(ValueError):
            self.review()
        self.session.end("doc", "v7")
        for owner, missed in (("", {"v8": "Away"}), ("doc", {}), ("doc", {"v8": " "}),
                              ("doc", {"v8": "Away", "v7": "Extra"})):
            with self.assertRaises(ValueError):
                self.session.review_close("doc", owner=owner, missed=missed)
        self.assertIsNone(self.session.report("doc"))

    def test_review_is_bound_to_actor_session_and_exact_latest_object(self):
        self.finish_seven()
        self.grants.update(("other", "practice", "site", "clinician", v.resident) for v in self.visits)
        prior = self.review()
        review = self.review()
        copy = replace(review)
        other = self.make(self.session.clinician_view("doc"))
        foreign = other.review_close("doc", owner="Dr. Lee", missed={"v8": "Unavailable"})
        for invalid in (None, prior, copy, foreign):
            with self.assertRaises(PermissionError):
                self.session.confirm_close("doc", invalid)
        with self.assertRaises(PermissionError):
            self.session.confirm_close("other", review)
        self.assertIsNone(self.session.report("doc"))
        self.assertEqual(self.session.confirm_close("doc", review), review.report)

    def test_corrupted_report_is_rejected_before_any_visit_changes(self):
        self.finish_seven()
        review = self.review()
        # Simulate an adapter replacing the payload even on a frozen review.
        object.__setattr__(review, "report", replace(review.report, holds=0))
        with self.assertRaises(PermissionError):
            self.session.confirm_close("doc", review)
        self.assertIsNone(self.session.report("doc"))
        self.assertEqual(self.session.progress("v8"), "skipped")
        fresh = self.review()
        saved = self.session.confirm_close("doc", fresh)
        object.__setattr__(fresh, "report", replace(saved, holds=0))
        with self.assertRaises(PermissionError):
            self.session.confirm_close("doc", fresh)
        self.assertEqual(self.session.report("doc").holds, 8)

    def test_review_preserves_individual_billing_holds_with_no_outstanding_work(self):
        visits = (self.visits[0], replace(self.visits[1], billing_hold=False))
        session = self.make(visits)
        review = session.review_close("doc", owner="", missed={})
        self.assertEqual((review.report.holds, review.report.wrapped), (1, 2))
        self.assertEqual(session.confirm_close("doc", review), review.report)
        self.assertEqual(session.clinician_view("doc"), visits)

    def test_external_readiness_change_requires_a_new_review_even_after_restoration(self):
        source = {"v7": True, "v8": False}
        self.session = self.confirmed(source.get)
        self.finish_seven()
        stale = self.review()
        source["v8"] = True
        with self.assertRaises(PermissionError):
            self.session.confirm_close("doc", stale)
        source["v8"] = False
        with self.assertRaises(PermissionError):
            self.session.confirm_close("doc", stale)
        source["v8"] = True
        current = self.review()
        self.assertTrue(current.report.returned[0].ready)
        report = self.session.confirm_close("doc", current)
        self.assertEqual((report.seen, report.holds), (7, 8))
        self.assertEqual(self.session.progress("v8"), "queued")

    def test_local_changes_retire_previews_and_direct_close_cannot_be_claimed_as_confirmation(self):
        self.finish_seven()
        initial = self.review()
        self.session.set_ready("nurse", "v8", True)
        self.session.set_ready("nurse", "v8", False)
        with self.assertRaises(PermissionError):
            self.session.confirm_close("doc", initial)
        before_wrap = self.review()
        self.session.wrap("doc", "v7")
        with self.assertRaises(PermissionError):
            self.session.confirm_close("doc", before_wrap)
        direct = self.review()
        self.session.close("doc", owner="Dr. Lee", missed={"v8": "Unavailable"})
        with self.assertRaises(PermissionError):
            self.session.confirm_close("doc", direct)

    def test_full_access_is_rechecked_on_review_confirmation_and_replay(self):
        self.finish_seven()
        with self.assertRaises(PermissionError):
            self.session.review_close("nurse", owner="Nurse", missed={"v8": "Unavailable"})
        review = self.review()
        grant = ("doc", "practice", "site", "clinician", "A1")
        self.grants.remove(grant)
        with self.assertRaises(PermissionError):
            self.session.confirm_close("doc", review)
        self.grants.add(grant)
        self.assertIsNone(self.session.report("doc"))
        current = self.review()
        self.session.confirm_close("doc", current)
        self.grants.remove(grant)
        with self.assertRaises(PermissionError):
            self.session.confirm_close("doc", current)

    def test_simultaneous_confirmations_publish_one_closeout(self):
        self.finish_seven()
        review = self.review()
        barrier = Barrier(2)

        def confirm(_):
            barrier.wait(timeout=5)
            return self.session.confirm_close("doc", review)

        with ThreadPoolExecutor(max_workers=2) as pool:
            first, second = pool.map(confirm, range(2))
        self.assertIs(first, second)
        self.assertIs(first, self.session.report("doc"))
        self.assertEqual(len(first.returned), 1)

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
