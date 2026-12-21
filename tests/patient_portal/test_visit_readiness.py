from concurrent.futures import ThreadPoolExecutor
from dataclasses import FrozenInstanceError, fields, replace
from datetime import datetime, timedelta, timezone
from threading import Barrier
from unittest import TestCase
from unittest.mock import patch

from open_practice.patient_portal.accounts import PortalAccounts
from open_practice.patient_portal.facility_calendar import CalendarVisit
from open_practice.patient_portal.roster import FacilityRoster, ServicePeriod
from open_practice.patient_portal.visit_readiness import Entry, VisitReadiness


class VisitReadinessTests(TestCase):
    def setUp(self):
        self.now = datetime(2027, 1, 4, 8, tzinfo=timezone.utc)
        self.hour = timedelta(hours=1)
        self.store = PortalAccounts(clock=lambda: self.now)
        self.roster = FacilityRoster(clock=lambda: self.now)
        self.period = self.roster.admit("admit", ServicePeriod("north", "org", "A", "A1",
                                                              self.now - self.hour))
        self.visit = CalendarVisit("north", "org", "A", "A1", self.period.start, "provider",
                                   self.now + self.hour, self.now + 2 * self.hour)
        self.rows = [self.visit]
        self.session, self.selection, self.grant = self.login("first")
        self.during_read = lambda: None
        self.service = VisitReadiness(self.store, self.roster, self.read)

    def login(self, actor, operations=("schedule", "roster", "coordinate"), store=None, **kwargs):
        store = store or self.store
        user = store.sign_in(actor, verified=True)
        grant = store.add_login(actor, "north", "facility", "org", site="A", evidence="assignment",
                                operations=operations, **kwargs)
        return user, user.switch(grant.id), grant

    def read(self):
        yield from self.rows
        self.during_read()

    def entries(self):
        return self.service.entries(self.session, self.selection)

    def update(self, entry, ready):
        self.service.set_ready(self.session, self.selection, entry.token, ready)

    def test_explicit_answers_replace_old_tokens_and_keep_other_appointments_independent(self):
        later = replace(self.visit, start=self.visit.end, end=self.visit.end + self.hour)
        self.rows.insert(0, later)
        first, second = self.entries()
        self.assertEqual(first.visit, self.visit)
        self.assertIsNone(first.ready)
        self.assertEqual(self.entries(), (first, second))
        self.assertEqual({f.name for f in fields(Entry)}, {"visit", "ready", "token", "progress"})
        self.assertEqual(first.progress, "waiting")
        with self.assertRaises(FrozenInstanceError):
            first.ready = True
        for bad in (0, 1, "true", None):
            with self.assertRaises(ValueError):
                self.update(first, bad)
        self.update(first, False)
        self.assertIs(self.service.status(self.visit), False)
        self.assertIsNone(self.service.status(later))
        with self.assertRaises(PermissionError):
            self.update(first, True)
        changed, current = self.entries()
        self.assertNotEqual(first.token, changed.token)
        self.assertIs(changed.ready, False)
        self.assertEqual(current, second)
        self.update(changed, True)
        self.assertIs(self.service.status(self.visit), True)

    def test_progress_limits_tokens_to_waiting_and_skipped_and_hides_wrap_up(self):
        stages = ("waiting", "skipped", "in_contact", "seen", "wrapped", "queued")
        progress = {replace(self.visit, start=self.visit.start + i * self.hour,
                            end=self.visit.end + i * self.hour): stage for i, stage in enumerate(stages)}
        self.rows = list(progress)
        self.service = VisitReadiness(self.store, self.roster, self.read, progress=progress.__getitem__)
        entries = self.entries()
        self.assertEqual([e.progress for e in entries],
                         ["waiting", "skipped", "in_contact", "seen", "seen", "queued"])
        self.assertNotIn("wrapped", repr(entries))
        for entry in entries[:2]:
            self.assertIsInstance(entry.token, str)
            self.update(entry, True)
            self.assertIs(self.service.status(entry.visit), True)
        for entry in entries[2:]:
            self.assertIsNone(entry.token)
        self.assertEqual(self.entries()[1].progress, "skipped")

    def test_outcomes_exclude_active_visits_and_never_create_edit_tokens(self):
        self.assertEqual(self.service.outcomes(self.session, self.selection), {})
        stages = ("waiting", "skipped", "in_contact", "seen", "wrapped", "queued")
        self.rows = [replace(self.visit, start=self.visit.start + i * self.hour,
                             end=self.visit.end + i * self.hour) for i in range(len(stages))]
        progress = dict(zip(self.rows, stages))
        self.service = VisitReadiness(self.store, self.roster, self.read, progress=progress.__getitem__)
        with patch("open_practice.patient_portal.visit_readiness.uuid4") as issue:
            actual = self.service.outcomes(self.session, self.selection)
            issue.assert_not_called()
        self.assertEqual(actual, {self.rows[3]: "seen", self.rows[4]: "seen", self.rows[5]: "queued"})

    def test_outcomes_read_only_selected_admission_and_retire_old_tokens(self):
        reads = []

        def progress(visit):
            self.assertFalse(self.service._lock.locked())
            self.assertFalse(self.roster._lock.locked())
            reads.append(visit)
            return stage

        stage = "waiting"
        self.service = VisitReadiness(self.store, self.roster, self.read, progress=progress)
        entry, = self.entries()
        self.roster.admit("west", replace(self.period, site="B", resident="B1"))
        self.roster.admit("other", replace(self.period, practice="other"))
        self.rows.extend([replace(self.visit, site="B", resident="B1"),
                          replace(self.visit, practice="other"),
                          replace(self.visit, service_start=self.period.start - self.hour)])
        stage = "wrapped"
        self.assertEqual(self.service.outcomes(self.session, self.selection), {self.visit: "seen"})
        self.assertEqual(reads, [self.visit, self.visit])
        stage = "waiting"
        with self.assertRaises(PermissionError):
            self.update(entry, True)

    def test_rebooked_and_held_are_terminal_outcomes_without_readiness_edits(self):
        for terminal in ("rebooked", "held"):
            stage = "waiting"
            self.service = VisitReadiness(self.store, self.roster, self.read, progress=lambda _: stage)
            earlier, = self.entries()
            stage = terminal
            with self.assertRaises(PermissionError):
                self.update(earlier, True)
            current, = self.entries()
            self.assertEqual(current.progress, terminal)
            self.assertIsNone(current.token)
            self.assertIsNone(current.ready)
            self.assertEqual(self.service.outcomes(self.session, self.selection), {self.visit: terminal})

    def test_outcomes_reject_changed_confirmation_and_selection_during_progress(self):
        def progress(visit):
            change()
            return "queued"

        self.service = VisitReadiness(self.store, self.roster, self.read, progress=progress)
        for change in (lambda: self.rows.clear(), lambda: self.session.switch(self.grant.id)):
            self.rows = [self.visit]
            with self.assertRaises(PermissionError):
                self.service.outcomes(self.session, self.selection)

    def test_outcomes_recheck_transfer_or_withdrawal_after_progress(self):
        def progress(visit):
            if transfer:
                self.roster.transfer("move", self.period, "org", "B", at=self.now)
            else:
                self.store.revoke(self.grant.id)
            return "seen"

        self.service = VisitReadiness(self.store, self.roster, self.read, progress=progress)
        transfer = False
        with self.assertRaises(PermissionError):
            self.service.outcomes(self.session, self.selection)
        user, selected, _ = self.login("second")
        transfer = True
        with self.assertRaises(PermissionError):
            self.service.outcomes(user, selected)
        self.assertEqual(self.service.outcomes(user, selected), {})

    def test_contact_without_refresh_rejects_prior_tokens_for_every_editor(self):
        stage = "waiting"
        self.service = VisitReadiness(self.store, self.roster, self.read, progress=lambda _: stage)
        first, = self.entries()
        user, selected, _ = self.login("second")
        second, = self.service.entries(user, selected)
        stage = "in_contact"
        with self.assertRaises(PermissionError):
            self.update(first, True)
        self.assertIsNone(self.entries()[0].token)
        self.assertIsNone(self.service.status(self.visit))
        stage = "waiting"
        with self.assertRaises(PermissionError):
            self.service.set_ready(user, selected, second.token, False)
        self.assertNotEqual(self.entries()[0].token, first.token)

    def test_skip_requires_fresh_token_and_closing_the_visit_retires_it(self):
        stage = "waiting"
        self.service = VisitReadiness(self.store, self.roster, self.read, progress=lambda _: stage)
        first, = self.entries()
        stage = "skipped"
        with self.assertRaises(PermissionError):
            self.update(first, True)
        skipped, = self.entries()
        self.update(skipped, False)
        current, = self.entries()
        stage = "queued"
        with self.assertRaises(PermissionError):
            self.update(current, True)
        self.assertIs(self.service.status(self.visit), False)
        self.assertIsNone(self.entries()[0].token)

    def test_progress_is_read_only_for_authorized_rows_and_never_by_statuses(self):
        reads = []

        def progress(visit):
            self.assertFalse(self.service._lock.locked())
            self.assertFalse(self.roster._lock.locked())
            reads.append(visit)
            self.assertIsNone(self.service.status(visit))
            return "waiting"

        self.rows.extend([replace(self.visit, resident="unknown"), replace(self.visit, practice="other")])
        self.service = VisitReadiness(self.store, self.roster, self.read, progress=progress)
        user, selection, _ = self.login("limited", operations={"roster", "schedule"})
        with self.assertRaises(PermissionError):
            self.service.entries(user, selection)
        self.assertEqual(self.service.statuses((self.visit,)), {self.visit: None})
        self.assertEqual(reads, [])
        entry, = self.entries()
        self.update(entry, True)
        self.assertIs(self.service.status(self.visit), True)
        self.assertEqual(reads, [self.visit, self.visit])

    def test_unknown_progress_blocks_reads_and_writes_without_echoing_private_data(self):
        stage = "waiting"
        self.service = VisitReadiness(self.store, self.roster, self.read, progress=lambda _: stage)
        first, = self.entries()
        private = "private-note"
        for stage in (private, None, {"reason": private}):
            with self.assertRaises(PermissionError) as failure:
                self.entries()
            self.assertNotIn(private, str(failure.exception))
            with self.assertRaises(PermissionError) as outcome_error:
                self.service.outcomes(self.session, self.selection)
            self.assertNotIn(private, str(outcome_error.exception))
            with self.assertRaises(PermissionError):
                self.update(first, True)
        self.assertIsNone(self.service.status(self.visit))

    def test_revoke_during_progress_read_denies_update(self):
        def progress(_):
            if revoke:
                self.store.revoke(self.grant.id)
            return "waiting"

        revoke = False
        self.service = VisitReadiness(self.store, self.roster, self.read, progress=progress)
        first, = self.entries()
        revoke = True
        with self.assertRaises(PermissionError):
            self.update(first, True)
        self.assertIsNone(self.service.status(self.visit))

    def test_transfer_during_progress_read_denies_update(self):
        def progress(_):
            if transfer:
                self.roster.transfer("transfer", self.period, "org", "B", at=self.now)
            return "waiting"

        transfer = False
        self.service = VisitReadiness(self.store, self.roster, self.read, progress=progress)
        first, = self.entries()
        transfer = True
        with self.assertRaises(PermissionError):
            self.update(first, True)
        self.assertEqual(self.entries(), ())

    def test_all_three_grants_and_original_store_required_before_read(self):
        self.during_read = lambda: self.fail("Unauthorized appointment read")
        for missing in ("schedule", "roster", "coordinate"):
            rights = {"schedule", "roster", "coordinate"} - {missing}
            user, selection, _ = self.login(missing, rights)
            with self.assertRaises(PermissionError):
                self.service.entries(user, selection)
            with self.assertRaises(PermissionError):
                self.service.outcomes(user, selection)
            with self.assertRaises(PermissionError):
                self.service.set_ready(user, selection, "unknown", True)
        user, selection, _ = self.login("first", store=PortalAccounts())
        with self.assertRaises(PermissionError):
            self.service.entries(user, selection)
        with self.assertRaises(PermissionError):
            self.service.outcomes(user, selection)

    def test_staff_board_reads_once_and_returns_only_requested_current_visits(self):
        second = replace(self.visit, start=self.visit.end, end=self.visit.end + self.hour)
        extra = replace(second, start=second.end, end=second.end + self.hour)
        held = replace(self.visit, provider="unconfirmed")
        self.rows.extend((second, extra))
        first_entry, second_entry, _ = self.entries()
        self.update(first_entry, True)
        self.update(second_entry, False)
        reads = []
        self.during_read = lambda: reads.append("read")
        answers = self.service.statuses(iter((self.visit, second, held)))
        self.assertEqual(answers, {self.visit: True, second: False, held: None})
        self.assertEqual(reads, ["read"])
        self.rows.remove(second)
        self.assertEqual(self.service.statuses((self.visit, second)), {self.visit: True, second: None})

    def test_expiry_and_logout_during_read_stop_the_update(self):
        end = self.now + timedelta(minutes=5)
        user, selection, _ = self.login("limited", expires_at=end)
        entry, = self.service.entries(user, selection)
        self.during_read = lambda: setattr(self, "now", end)
        with self.assertRaises(PermissionError):
            self.service.set_ready(user, selection, entry.token, True)
        pending, = self.entries()
        self.session.logout()
        with self.assertRaises(PermissionError):
            self.update(pending, False)
        self.assertIsNone(self.service.status(self.visit))

    def test_hide_unrelated_practice_site_organization_and_out_of_period_visits(self):
        for key, changes in (("south", dict(practice="south")),
                             ("other", dict(organization="other", resident="A2")),
                             ("B", dict(site="B", resident="B1"))):
            self.roster.admit(key, replace(self.period, **changes))
            self.rows.append(replace(self.visit, **changes))
        self.rows.append(replace(self.visit, service_start=self.period.start - self.hour))
        entry, = self.entries()
        self.assertEqual(entry.visit, self.visit)
        self.roster.discharge("leave", self.period, at=self.visit.end - timedelta(seconds=1))
        with self.assertRaises(PermissionError):
            self.update(entry, True)
        self.assertEqual(self.entries(), ())

    def test_coordinators_cannot_replay_tokens_even_when_status_cycles_back(self):
        first, = self.entries()
        self.update(first, False)
        prior, = self.entries()
        user, selected, _ = self.login("second")
        current, = self.service.entries(user, selected)
        with self.assertRaises(PermissionError):
            self.service.set_ready(user, selected, prior.token, True)
        self.service.set_ready(user, selected, current.token, True)
        new, = self.service.entries(user, selected)
        self.service.set_ready(user, selected, new.token, False)
        with self.assertRaises(PermissionError):
            self.update(prior, True)
        self.assertIs(self.service.status(self.visit), False)

    def test_two_concurrent_updates_from_the_same_revision_have_one_winner(self):
        user, selection, _ = self.login("second")
        a, = self.entries()
        b, = self.service.entries(user, selection)
        ready = Barrier(2)

        def attempt(args):
            ready.wait(timeout=5)
            try:
                self.service.set_ready(*args)
                return args[-1]
            except PermissionError:
                return None

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(attempt, [(self.session, self.selection, a.token, True),
                                              (user, selection, b.token, False)]))
        self.assertEqual(results.count(None), 1)
        self.assertIn(self.service.status(self.visit), [value for value in results if value is not None])

    def test_changed_or_held_appointment_requires_fresh_availability(self):
        for changes in ({"provider": "cover"}, {"start": self.visit.start + timedelta(minutes=5)},
                        {"end": self.visit.end + self.hour}):
            self.rows = [self.visit]
            entry, = self.entries()
            self.update(entry, True)
            pending, = self.entries()
            replacement = replace(self.visit, **changes)
            self.rows = [replacement]
            with self.assertRaises(PermissionError):
                self.update(pending, False)
            self.assertIsNone(self.service.status(self.visit))
            self.assertIsNone(self.service.status(replacement))
        self.rows = [self.visit]
        entry, = self.entries()
        self.update(entry, True)
        prior, = self.entries()
        self.rows.clear()
        self.assertIsNone(self.service.status(self.visit))
        self.rows = [self.visit]
        with self.assertRaises(PermissionError):
            self.update(prior, True)
        self.assertIsNone(self.entries()[0].ready)

    def test_transfer_and_readmission_do_not_reuse_a_readiness_answer(self):
        prior, = self.entries()
        self.update(prior, True)
        pending, = self.entries()
        destination = self.roster.transfer("move", self.period, "org", "B", at=self.now)
        self.assertIsNone(self.service.status(self.visit))
        self.now += timedelta(minutes=5)
        self.roster.transfer("return", destination, "org", "A", at=self.now)
        self.rows.append(replace(self.visit, service_start=self.now))
        with self.assertRaises(PermissionError):
            self.update(pending, False)
        current, = self.entries()
        self.assertEqual(current.visit.service_start, self.now)
        self.assertIsNone(current.ready)

    def test_new_selection_session_logout_and_revocation_block_old_tokens(self):
        first, = self.entries()
        again = self.store.sign_in("first", verified=True)
        selected = again.switch(self.grant.id)
        with self.assertRaises(PermissionError):
            self.service.set_ready(again, selected, first.token, True)
        self.selection = self.session.switch(self.grant.id)
        with self.assertRaises(PermissionError):
            self.update(first, True)
        active, = self.entries()
        self.during_read = lambda: self.store.revoke(self.grant.id)
        with self.assertRaises(PermissionError):
            self.update(active, True)
        self.during_read = lambda: None
        self.assertIsNone(self.service.status(self.visit))
        with self.assertRaises(PermissionError):
            self.service.entries(again, selected)

    def test_slower_refresh_cannot_replace_newer_entries(self):
        latest = []

        def refresh():
            self.during_read = lambda: None
            self.rows = [replace(self.visit, provider="updated")]
            latest.extend(self.entries())

        self.during_read = refresh
        with self.assertRaises(PermissionError):
            self.entries()
        self.update(latest[0], True)
        self.assertIs(self.service.status(self.rows[0]), True)

    def test_delayed_hold_cannot_erase_a_newer_coordinator_answer(self):
        user, selected, _ = self.login("second")

        def reconfirm():
            self.during_read = lambda: None
            self.rows = [self.visit]
            current, = self.service.entries(user, selected)
            self.service.set_ready(user, selected, current.token, True)

        for read_held in (self.entries, self.service.reconcile, lambda: self.service.status(self.visit)):
            first, = self.entries()
            self.update(first, False)
            self.rows = []
            self.during_read = reconfirm
            self.assertFalse(read_held())
            self.assertIs(self.service.status(self.visit), True)

    def test_ambiguous_or_non_calendar_records_fail_closed(self):
        for bad in (self.visit, {"visit": self.visit, "route": "private"}):
            self.rows = [self.visit, bad]
            with self.assertRaises(ValueError):
                self.entries()
        with self.assertRaises(ValueError):
            self.service.status("unknown")
