from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from itertools import permutations
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch

from open_practice import hooks, rebalance_scheduler
from open_practice.rebalance import RebalanceReview, WeekInputs
from open_practice.rebalance_inbox import ReviewInbox
from open_practice.rebalance_scheduler import ReviewTarget, scheduled_review
from open_practice.round_events import WeeklyRebalance
from open_practice.rounds_simulator import Block, Visit


MONDAY = date(2027, 1, 4)
STAFF = "scheduler"
REVIEWER = "manager"
PRACTICE = "practice-a"


class RebalanceReviewTests(TestCase):
    def setUp(self):
        sites = ("E1", "W1", "E2", "W2")
        block = Block("doctor", 180, "private", "private", frozenset(sites), buffer=15)
        self.visits = [Visit(site, site, 30) for site in sites]
        self.travel = {(a, b): 5 if a[0] == b[0] else 35 for a, b in permutations(sites, 2)}
        for site in sites:
            self.travel["private", site] = self.travel[site, "private"] = 15
        self.overhead = dict.fromkeys(sites, 5)
        self.baseline = [list(sites[:2]), list(sites[2:])]
        self.inputs = WeekInputs(block, block, self.visits, self.travel, self.overhead,
                                 self.baseline, protected=("E1",), revision=1)
        self.staff = {(actor, PRACTICE) for actor in (STAFF, REVIEWER)}
        self.staff.add(("outside", "practice-b"))
        self.reads = []
        self.board = RebalanceReview(PRACTICE, authorize=lambda a, p: (a, p) in self.staff,
                                     read=self.read)

    def read(self, practice, week):
        self.reads.append((practice, week))
        return self.inputs

    def create_inbox(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "reviews.sqlite"
        self.monday = datetime.combine(MONDAY, datetime.min.time(), tzinfo=timezone.utc)
        return ReviewInbox(self.path, self.board)

    def test_inbox_survives_worker_restart_and_separates_read_receipts(self):
        inbox = self.create_inbox()
        target = inbox.target(STAFF, enabled=True)
        with ThreadPoolExecutor(2) as pool:
            list(pool.map(target.run, (self.monday, self.monday)))
        notice = inbox.notice(REVIEWER, MONDAY)
        self.assertFalse(notice.read)
        self.assertTrue(inbox.notice(REVIEWER, MONDAY, acknowledge=notice.key).read)
        fresh = RebalanceReview(PRACTICE, authorize=lambda a, p: (a, p) in self.staff, read=self.read)
        reopened = ReviewInbox(self.path, fresh)
        self.assertTrue(reopened.notice(REVIEWER, MONDAY).read)
        self.assertEqual(fresh.history(REVIEWER), ())
        reopened.target(STAFF, enabled=True).run(self.monday)
        self.assertTrue(reopened.notice(REVIEWER, MONDAY).read)
        self.assertFalse(reopened.notice(STAFF, MONDAY).read)
        self.assertEqual(self.board.history(REVIEWER)[0].status, "pending")
        self.assertNotIn(b"private", self.path.read_bytes())

    def test_inbox_rejects_stale_acknowledgment_and_revision_rollback(self):
        inbox = self.create_inbox()
        job = inbox.target(STAFF, enabled=True)
        job.run(self.monday)
        original = inbox.notice(REVIEWER, MONDAY)
        self.inputs = replace(self.inputs, timing_revision=1)
        self.assertIsNone(inbox.notice(REVIEWER, MONDAY))
        self.assertEqual(len(self.board.history(REVIEWER)), 1)
        job.run(self.monday)
        with self.assertRaises(ValueError):
            inbox.notice(REVIEWER, MONDAY, acknowledge=original.key)
        self.assertFalse(inbox.notice(REVIEWER, MONDAY).read)
        self.inputs = replace(self.inputs, revision=2, timing_revision=0)
        fresh = RebalanceReview(PRACTICE, authorize=lambda a, p: (a, p) in self.staff, read=self.read)
        worker = ReviewInbox(self.path, fresh)
        retry = worker.target(STAFF, enabled=True)
        with self.assertRaises(ValueError):
            retry.run(self.monday)
        self.inputs = replace(self.inputs, revision=3, timing_revision=1)
        retry.run(self.monday)
        self.assertEqual(worker.notice(STAFF, MONDAY).key.calendar_revision, 3)

    def test_worker_with_stale_calendar_cannot_decide_after_another_delivery(self):
        inbox = self.create_inbox()
        job = inbox.target(STAFF, enabled=True)
        job.run(self.monday)
        old = self.inputs
        other = RebalanceReview(PRACTICE, authorize=lambda a, p: (a, p) in self.staff, read=lambda *_: old)
        ReviewInbox(self.path, other)
        prior = other.propose(STAFF, MONDAY)
        self.inputs = replace(self.inputs, revision=2)
        job.run(self.monday)
        with self.assertRaises(ValueError):
            other.review(REVIEWER, prior.id, "approve")
        self.assertEqual(inbox.notice(STAFF, MONDAY).key.calendar_revision, 2)

    def test_closed_revision_stays_closed_for_existing_worker_and_restart(self):
        inbox = self.create_inbox()
        for revision, decision in enumerate(("decline", "approve"), 1):
            self.inputs = replace(self.inputs, revision=revision)
            inbox.target(STAFF, enabled=True).run(self.monday)
            notice = inbox.notice(REVIEWER, MONDAY)
            worker = RebalanceReview(PRACTICE, authorize=lambda a, p: (a, p) in self.staff, read=self.read)
            concurrent = ReviewInbox(self.path, worker)
            other = worker.propose(STAFF, MONDAY)
            proposal = self.board.propose(STAFF, MONDAY)
            closed = self.board.review(REVIEWER, proposal.id, decision)
            with self.assertRaises(ValueError):
                worker.review(REVIEWER, other.id, "approve")
            fresh = RebalanceReview(PRACTICE, authorize=lambda a, p: (a, p) in self.staff, read=self.read)
            restarted = ReviewInbox(self.path, fresh)
            for host, board in ((concurrent, worker), (restarted, fresh)):
                self.assertIsNone(host.notice(REVIEWER, MONDAY))
                with self.assertRaises(ValueError):
                    host.notice(REVIEWER, MONDAY, acknowledge=notice.key)
                host.target(STAFF, enabled=True).run(self.monday)
                self.assertEqual(board.propose(STAFF, MONDAY).status, closed.status)

    def test_inbox_hides_closed_reviews_and_other_practices(self):
        inbox = self.create_inbox()
        inbox.target(STAFF, enabled=True).run(self.monday)
        other = RebalanceReview("practice-b", authorize=lambda a, p: (a, p) in self.staff, read=self.read)
        self.assertIsNone(ReviewInbox(self.path, other).notice("outside", MONDAY))
        with self.assertRaises(PermissionError):
            inbox.notice("outside", MONDAY)
        proposal, = self.board.history(STAFF)
        self.board.review(REVIEWER, proposal.id, "decline")
        self.assertIsNone(inbox.notice(REVIEWER, MONDAY))

    def run_timer(self, *, flag=1, day=MONDAY, actor=STAFF, app="host", duplicate=False, extra=()):
        site = Mock(conf={"open_practice_weekly_rebalance": flag, "open_practice_rebalance_host_app": app})
        site.get_installed_apps.return_value = ["host"]
        target = ReviewTarget(actor, WeeklyRebalance(self.board, enabled=True), self.inbox)
        host = Mock()
        host.weekly_targets.return_value = [target, target] if duplicate else [target, *extra]
        self.timer_db = site.db
        clock = Mock()
        clock.now.return_value = datetime.combine(day, datetime.min.time(), tzinfo=timezone.utc)
        with patch.dict("sys.modules", {"frappe": site, "host.rebalance_site": host}), \
                patch.object(rebalance_scheduler, "datetime", clock):
            scheduled_review()
        return site

    def test_timer_defaults_off_and_rejects_uninstalled_or_duplicate_targets(self):
        self.inbox = Mock()
        for value in (None, False, True, 0, "1"):
            self.run_timer(flag=value).get_installed_apps.assert_not_called()
        self.run_timer(day=MONDAY - timedelta(days=1)).get_installed_apps.assert_not_called()
        with self.assertRaises(RuntimeError):
            self.run_timer(app="uninstalled")
        with self.assertRaises(ValueError):
            self.run_timer(duplicate=True)
        with self.assertRaises(PermissionError):
            self.run_timer(actor="outside")
        self.assertEqual(self.reads, [])
        self.inbox.assert_not_called()

    def test_practice_failure_isolated_from_other_reviews(self):
        self.inbox = Mock()
        other = RebalanceReview("practice-b", authorize=lambda a, p: (a, p) in self.staff, read=self.read)
        second = ReviewTarget("outside", WeeklyRebalance(other, enabled=True), Mock())
        with self.assertRaises(PermissionError):
            self.run_timer(actor="revoked", extra=(second,))
        self.inbox.assert_not_called()
        second.enqueue.assert_called_once()
        self.timer_db.rollback.assert_called_once()
        self.timer_db.commit.assert_called_once()
        self.run_timer(extra=(second,))
        self.inbox.assert_called_once()
        self.assertEqual(second.enqueue.call_args_list[0], second.enqueue.call_args_list[1])

    def test_registered_timer_shares_manual_review_and_retries_with_stable_key(self):
        self.assertIn("open_practice.rebalance_scheduler.scheduled_review",
                      hooks.scheduler_events["cron"]["15 12 * * *"])
        self.inbox = Mock(side_effect=[InterruptedError(), None, None])
        with self.assertRaises(InterruptedError):
            self.run_timer()
        self.run_timer()
        self.assertEqual(self.inbox.call_args_list[0], self.inbox.call_args_list[1])
        key, proposal = self.inbox.call_args.args
        self.assertEqual((key.practice, key.monday), (PRACTICE, MONDAY.isoformat()))
        self.assertEqual(self.board.propose(REVIEWER, MONDAY), proposal)
        self.assertEqual(proposal.trigger, "weekly")
        self.board.review(REVIEWER, proposal.id, "decline")
        self.run_timer()
        self.assertEqual(self.inbox.call_count, 2)
        self.inputs = replace(self.inputs, timing_revision=1)
        self.run_timer()
        self.assertNotEqual(self.inbox.call_args.args[0], key)
        self.assertEqual(self.inbox.call_args.args[1].status, "pending")

    def test_manual_and_weekly_share_one_review_for_the_same_week(self):
        proposal = self.board.propose(STAFF, MONDAY, trigger="weekly")
        sunday = MONDAY + timedelta(days=6)
        self.assertEqual(self.board.propose(REVIEWER, sunday), proposal)
        self.assertEqual((proposal.week, proposal.revision, proposal.trigger), (MONDAY, 1, "weekly"))
        self.assertEqual(self.reads, [(PRACTICE, MONDAY)] * 2)
        result = proposal.result
        self.assertEqual([p.drive_minutes for p in result.baseline], [65, 65])
        self.assertEqual([p.drive_minutes for p in result.proposal], [35, 35])
        self.assertEqual(result.saved_minutes, 60)
        self.assertEqual(set(result.moved_sites), {"E2", "W1"})
        self.assertIn("E1", result.proposal[0].order)
        self.assertEqual(self.board.history(STAFF), (proposal,))
        self.assertEqual(len(self.board.audit(STAFF)), 1)

    def test_approval_keeps_baseline_unchanged_and_cannot_be_replayed(self):
        original = self.board.propose(STAFF, MONDAY)
        approved = self.board.review(REVIEWER, original.id, "approve")
        self.assertEqual((approved.status, approved.reviewer), ("approved", REVIEWER))
        self.assertEqual(self.board.propose(STAFF, MONDAY), approved)
        self.assertEqual(self.inputs.baseline, (("E1", "W1"), ("E2", "W2")))
        self.assertEqual(approved.result, original.result)
        self.assertEqual(original.status, "pending")
        with self.assertRaises(ValueError):
            self.board.review(STAFF, original.id, "decline")
        events = self.board.audit(STAFF)
        self.assertEqual([(e.actor, e.action, e.status, e.revision) for e in events],
                         [(STAFF, "manual", "pending", 1), (REVIEWER, "approve", "approved", 1)])
        self.assertNotIn("private", repr((events, approved, self.inputs)))

    def test_new_booking_invalidates_approval_and_preserves_review_history(self):
        proposal = self.board.propose(STAFF, MONDAY)
        booking = Visit("booked", "W1", 15)
        self.inputs = replace(self.inputs, visits=(*self.visits, booking),
                              protected=("E1", "W1"), revision=2)
        stale = self.board.review(REVIEWER, proposal.id, "approve")
        self.assertEqual(stale.status, "stale")
        event = self.board.audit(STAFF)[-1]
        self.assertEqual((event.revision, event.observed_revision), (1, 2))
        current = self.board.propose(STAFF, MONDAY)
        self.assertNotEqual(stale.id, current.id)
        self.assertIn("booked", current.result.proposal[0].scheduled)
        self.assertEqual(current.result.moved_sites, ())
        self.assertEqual(self.board.history(REVIEWER), (stale, current))
        self.assertEqual(stale.result.saved_minutes, 60)

    def test_older_read_does_not_consume_the_current_review(self):
        old = self.inputs
        self.inputs = replace(old, revision=2)
        proposal = self.board.propose(STAFF, MONDAY)
        before = self.board.audit(STAFF)
        self.inputs = old
        with self.assertRaises(ValueError):
            self.board.propose(STAFF, MONDAY)
        with self.assertRaises(ValueError):
            self.board.review(REVIEWER, proposal.id, "approve")
        self.assertEqual(self.board.audit(STAFF), before)
        self.inputs = replace(old, revision=2)
        self.assertEqual(self.board.propose(STAFF, MONDAY), proposal)
        self.assertEqual(self.board.review(REVIEWER, proposal.id, "approve").status, "approved")

    def test_refresh_cannot_return_to_older_or_conflicting_booking_data(self):
        proposal = self.board.propose(STAFF, MONDAY)
        newest = replace(self.inputs, revision=3)
        self.inputs = newest
        stale = self.board.review(STAFF, proposal.id, "approve")
        self.assertEqual(stale.status, "stale")
        for bad in (replace(newest, revision=2), replace(newest, protected=("W1",))):
            self.inputs = bad
            with self.assertRaises(ValueError):
                self.board.propose(STAFF, MONDAY)
        self.inputs = newest
        fresh = self.board.propose(STAFF, MONDAY)
        self.assertEqual(fresh.revision, 3)
        self.assertEqual(self.board.history(STAFF), (stale, fresh))

    def test_supersede_before_review_and_keep_unresolved_demand(self):
        first = self.board.propose(STAFF, MONDAY)
        pending = Visit("needs-review", "W2", None)
        self.inputs = replace(self.inputs, revision=2, visits=(*self.visits, pending))
        second = self.board.propose(STAFF, MONDAY)
        self.assertEqual(self.board.history(STAFF)[0].status, "stale")
        self.assertEqual(second.result.proposal[1].pending, ("needs-review",))
        with self.assertRaises(ValueError):
            self.board.review(STAFF, first.id, "approve")
        self.assertEqual([e.action for e in self.board.audit(STAFF)], ["manual", "supersede", "manual"])

    def test_declined_proposal_stays_closed_and_next_week_is_independent(self):
        proposal = self.board.propose(STAFF, MONDAY)
        declined = self.board.review(REVIEWER, proposal.id, "decline")
        self.assertEqual(declined.status, "declined")
        self.assertEqual(self.board.propose(STAFF, MONDAY, trigger="weekly"), declined)
        next_week = self.board.propose(STAFF, MONDAY + timedelta(days=7))
        self.assertEqual(next_week.status, "pending")
        self.assertEqual(self.board.history(STAFF), (declined, next_week))

    def test_snapshot_copies_inputs_and_detects_travel_change_without_revision(self):
        first = self.board.propose(STAFF, MONDAY)
        self.travel["E1", "E2"] = 7
        self.overhead["W1"] = 80
        self.baseline[0].reverse()
        self.visits.clear()
        self.assertEqual(self.inputs.compare(), first.result)
        self.inputs = replace(self.inputs, travel=self.travel)
        self.assertEqual(self.board.review(STAFF, first.id, "approve").status, "stale")
        with self.assertRaises(ValueError):
            self.board.propose(STAFF, MONDAY)

    def test_capacity_change_and_revision_only_change_each_require_review(self):
        proposal = self.board.propose(STAFF, MONDAY)
        self.inputs = replace(self.inputs, first=replace(self.inputs.first, minutes=170))
        self.assertEqual(self.board.review(STAFF, proposal.id, "approve").status, "stale")
        self.inputs = replace(self.inputs, revision=2)
        proposal = self.board.propose(STAFF, MONDAY)
        self.inputs = replace(self.inputs, revision=3)
        self.assertEqual(self.board.review(STAFF, proposal.id, "approve").status, "stale")

    def test_staff_grants_checked_for_every_operation(self):
        proposal = self.board.propose(STAFF, MONDAY)
        self.staff.remove((STAFF, PRACTICE))
        for actor in (STAFF, "outside"):
            with self.assertRaises(PermissionError):
                self.board.review(actor, proposal.id, "approve")
            with self.assertRaises(PermissionError):
                self.board.history(actor)
            with self.assertRaises(PermissionError):
                self.board.audit(actor)
            with self.assertRaises(PermissionError):
                self.board.propose(actor, MONDAY)
        self.assertEqual(self.board.history(REVIEWER), (proposal,))
        self.assertEqual(len(self.reads), 1)

    def test_access_lost_during_refresh_cannot_complete_approval(self):
        def read_and_revoke(practice, week):
            self.staff.discard((REVIEWER, practice))
            return self.read(practice, week)

        board = RebalanceReview(PRACTICE, authorize=lambda a, p: (a, p) in self.staff,
                                read=read_and_revoke)
        proposal = board.propose(STAFF, MONDAY)
        self.staff.add((REVIEWER, PRACTICE))
        with self.assertRaises(PermissionError):
            board.review(REVIEWER, proposal.id, "approve")
        self.assertEqual(board.history(STAFF), (proposal,))

    def test_concurrent_manual_and_weekly_triggers_share_the_decision(self):
        def run(trigger):
            return self.board.propose(STAFF, MONDAY, trigger=trigger)

        with ThreadPoolExecutor(max_workers=4) as pool:
            proposals = list(pool.map(run, ["manual", "weekly"] * 5))
        self.assertEqual(len({p.id for p in proposals}), 1)
        self.assertEqual(len(self.board.history(STAFF)), 1)

    def test_invalid_actions_and_unknown_proposal_are_rejected(self):
        with self.assertRaises(ValueError):
            replace(self.inputs, revision=True)
        with self.assertRaises(ValueError):
            replace(self.inputs, protected="E1")
        with self.assertRaises(ValueError):
            self.board.propose(STAFF, MONDAY, trigger="auto")
        with self.assertRaises(ValueError):
            self.board.review(STAFF, "other-practice-id", "approve")
        proposal = self.board.propose(STAFF, MONDAY)
        with self.assertRaises(ValueError):
            self.board.review(STAFF, proposal.id, "publish")
        self.assertEqual(self.board.history(STAFF), (proposal,))
