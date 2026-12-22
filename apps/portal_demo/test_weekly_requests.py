import json
from datetime import timedelta
from secrets import token_hex
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from open_practice.patient_portal.facility_requests import DraftConflict
from open_practice.patient_portal.roster import ServicePeriod
from open_practice.patient_portal.workflows import Held
from portal import PortalUI
from portal_model import FlutterPortal
from practice import NOW, PRACTICE, Practice, select_role
from rounds import Planner, RosterForm, demand
from series import weekly_preview
from weekly_requests import PENDING, TWICE_WEEKLY, dated_totals


class WeeklyRequestTests(TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = folder.name
        self.practice = Practice(self.path)
        self.ui = FlutterPortal(self.practice)
        self.ui.sign_in("maya")
        self.ui.facility("N1")
        self.refs = ["N1-2", "N1-3", "N1-4"]
        self.form().apply(self.ui, self.refs, save=True)

    def form(self):
        return RosterForm(self.practice, self.ui.session, "N1")

    # Include the complete response in isolation checks without a random key matching a resident ID.
    @patch("portal_model.token_urlsafe", token_hex)
    def test_resident_review_lists_exact_dates_and_keeps_other_residents_after_restart(self):
        self.form().apply(self.ui, self.refs, save=False, weekday=2, every_weeks=2)
        form = self.form()
        label = "Review 3 dates for N1-3"
        html = PortalUI(self.practice)
        html.sign_in("maya")
        html.facility("N1")
        self.assertIn(label, html.render())

        def click(text):
            page = json.loads(self.ui.render())
            item, = [a for s in page["sections"] for a in s["actions"] if a["label"] == text]
            self.ui.act(item["key"], [])

        click(label)
        page = self.ui.render()
        for value in ("Resident N1-3", "Wed Jan 06", "Wed Jan 20", "Wed Feb 03"):
            self.assertIn(value, page)
        self.assertNotIn("N1-2", page)
        click("Keep requests")
        self.assertEqual(self.form().weekly, form.weekly)
        click(label)
        click("Confirm withdrawal")
        restored = Practice(self.path)
        current = RosterForm(restored, restored.login("maya"), "N1")
        self.assertEqual(current.weekly, tuple(r for r in form.weekly if r.resident != "N1-3"))
        self.assertIn("N1-3", current.available)
        with restored.connection() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM withdrawn_weekly_requests").fetchone()[0], 3)

    def test_add_one_date_preserves_originals_and_survives_restart(self):
        self.form().apply(self.ui, self.refs, save=False, weekday=0)
        before = self.form().weekly

        def click(text):
            page = json.loads(self.ui.render())
            item, = [a for s in page["sections"] for a in s["actions"] if a["label"] == text]
            self.ui.act(item["key"], [])

        click("Add a date for N1-3")
        self.assertNotIn("Request Mon Jan 11 for N1-3", self.ui.render())
        self.assertIn("additional patient minutes", self.ui.render())
        click("Request Fri Jan 08 for N1-3")
        restored = Practice(self.path)
        current = RosterForm(restored, restored.login("maya"), "N1").weekly
        added, = (row for row in current if row not in before)
        self.assertEqual((added.resident, added.day.day), ("N1-3", 8))
        self.assertEqual(tuple(row for row in current if row != added), before)

    def test_add_date_rechecks_estimate_and_full_visible_series(self):
        self.form().apply(self.ui, self.refs, save=False, weekday=0)
        form = self.form()
        rows = tuple(row for row in form.weekly if row.resident == "N1-3")
        args = form.session, form.selection, rows
        minutes, dates = form.queue.additional_dates(*args)
        for group, day, length in ((rows[:1], dates[0], minutes), (rows, dates[0], minutes + 1),
                                   (rows, rows[0].day, minutes)):
            with self.assertRaises(Held):
                form.queue.add_date(form.session, form.selection, group, day, length)
        form.queue.add_date(*args, dates[0], minutes)
        for day in dates[:2]:
            with self.assertRaises(Held):
                form.queue.add_date(*args, day, minutes)
        self.assertEqual(len(self.form().weekly), 10)

    @patch("portal_model.token_urlsafe", token_hex)
    def test_discharge_during_add_date_returns_to_the_remaining_roster(self):
        self.form().apply(self.ui, self.refs, save=False, weekday=0)
        page = json.loads(self.ui.render())
        item, = [a for s in page["sections"] for a in s["actions"] if a["label"] == "Add a date for N1-3"]
        self.ui.act(item["key"], [])
        self.assertIn("Request another date", self.ui.render())
        roster = self.practice.roster
        period = roster.active_periods(PRACTICE, "group-N1", "N1", ("N1-3",))["N1-3"]
        roster.discharge("ended", period, at=NOW + timedelta(minutes=1))
        roster._clock = lambda: NOW + timedelta(minutes=2)
        refreshed = self.ui.render()
        self.assertNotIn("N1-3", refreshed)
        self.assertIn("Add a date for N1-2", refreshed)
        self.assertEqual(self.ui.who, "maya")

    def test_shorter_estimate_does_not_offer_a_date_still_stored_for_this_admission(self):
        ref = "N1-2"
        period = self.practice.roster.active_periods(PRACTICE, "group-N1", "N1", (ref,))[ref]
        shorter = self.practice._need(period)
        planner = Planner(self.practice, self.practice.login("maya"))
        for i in range(3):
            planner.closeout("N1", i)
        self.form().apply(self.ui, self.refs, save=True)
        self.form().apply(self.ui, self.refs, save=False, weekday=0)
        existing = tuple(row for row in self.form().weekly if row.resident == ref)
        self.assertLess(shorter.minutes, existing[1].minutes)
        end = NOW.replace(hour=9, minute=21) + timedelta(days=7)
        self.practice.roster.discharge("ending", period, at=end)
        form = self.form()
        rows = tuple(row for row in form.weekly if row.resident == ref)
        self.assertEqual(rows, existing[:1])
        with patch.object(form.queue, "resolve", return_value=shorter):
            minutes, options = form.queue.additional_dates(form.session, form.selection, rows)
        self.assertEqual(minutes, shorter.minutes)
        self.assertTrue(options)
        self.assertNotIn(existing[1].day, options)

    def test_add_date_needs_fresh_estimate_and_same_site(self):
        self.form().apply(self.ui, self.refs, save=False, weekday=0)
        form = self.form()
        rows = tuple(row for row in form.weekly if row.resident == "N1-4")
        args = form.session, form.selection, rows
        minutes, dates = form.queue.additional_dates(*args)
        planner = Planner(self.practice, self.practice.login("maya"))
        for i in range(3):
            planner.closeout("N1", i)
        with self.assertRaises(Held):
            form.queue.add_date(*args, dates[0], minutes)
        current, _ = form.queue.additional_dates(*args)
        self.assertNotEqual(current, minutes)
        select_role(self.ui.session, "facility", "N2")
        with self.assertRaises(PermissionError):
            form.queue.add_date(*args, dates[0], current)
        self.assertEqual(self.form().weekly, form.weekly)

    def test_coordinator_can_withdraw_only_dates_visible_to_their_login(self):
        self.form().apply(self.ui, self.refs, save=False, weekday=0)
        self.practice.verify()
        session = self.practice.login("lea")
        self.practice.accounts.add_login(session._actor, PRACTICE, "facility", "group-N1", site="N1",
                                         evidence="shift", operations=("roster", "coordinate", "schedule"),
                                         expires_at=NOW + timedelta(days=9))
        form = RosterForm(self.practice, session, "N1")
        full = tuple(row for row in self.form().weekly if row.resident == "N1-3")
        visible = tuple(row for row in form.weekly if row.resident == "N1-3")
        args = form.session, form.selection, visible
        minutes, choices = form.queue.additional_dates(*args)
        self.assertTrue(choices)
        late = full[-1].day + timedelta(days=2)
        self.assertNotIn(late, choices)
        with self.assertRaises(Held):
            form.queue.add_date(*args, late, minutes)
        self.assertEqual(visible, full[:2])
        with self.assertRaises(Held):
            form.queue.withdraw_resident(session, form.selection, full)
        form.queue.withdraw_resident(session, form.selection, visible)
        after = self.form()
        self.assertEqual(tuple(r for r in after.weekly if r.resident == "N1-3"), full[2:])
        self.assertNotIn("N1-3", after.available)

    def test_resident_withdrawal_rejects_subset_mixed_and_moved_rows(self):
        self.form().apply(self.ui, self.refs, save=False, weekday=0)
        form = self.form()
        group = tuple(r for r in form.weekly if r.resident == "N1-2")
        for invalid in (group[:2], form.weekly[:3], group[::-1]):
            with self.assertRaises(Held):
                form.queue.withdraw_resident(form.session, form.selection, invalid)
        self.ui.move_request(form, group[1], group[1].alternate())
        with self.assertRaises(Held):
            form.queue.withdraw_resident(form.session, form.selection, group)
        self.assertEqual(len(self.form().weekly), 9)

    def test_resident_withdrawal_rolls_back_when_a_later_archive_is_skipped(self):
        self.form().apply(self.ui, self.refs, save=False, weekday=0)
        form = self.form()
        group = tuple(r for r in form.weekly if r.resident == "N1-2")
        with self.practice.connection() as db:
            db.execute("CREATE TRIGGER skip_archive BEFORE INSERT ON withdrawn_weekly_requests "
                       "WHEN NEW.day='2027-01-11' BEGIN SELECT RAISE(IGNORE); END")
        with self.assertRaises(Held):
            form.queue.withdraw_resident(form.session, form.selection, group)
        self.assertEqual(self.form().weekly, form.weekly)
        with self.practice.connection() as db:
            self.assertFalse(db.execute("SELECT 1 FROM withdrawn_weekly_requests").fetchone())

    def test_totals_track_moves_and_withdrawals_using_submitted_minutes(self):
        self.form().apply(self.ui, self.refs, save=False, weekday=0, every_weeks=4)
        form = self.form()
        self.ui.move_request(form, form.weekly[0], NOW.date() + timedelta(days=4))
        updated = self.form()
        self.ui.withdraw_request(updated, updated.weekly[-1])
        expected = [
            "Pending by date · 8 visits · 120 patient minutes at submission. No time is reserved.",
            "Mon Jan 04 · 2 visits · 30 patient minutes",
            "Fri Jan 08 · 1 visit · 15 patient minutes",
            "Mon Feb 01 · 3 visits · 45 patient minutes",
            "Mon Mar 01 · 2 visits · 30 patient minutes",
        ]
        planner = Planner(self.practice, self.practice.login("maya"))
        for i in range(3):
            planner.closeout("N1", i, include_return=True)
        restored = Practice(self.path)
        session = restored.login("maya")
        self.assertEqual(dated_totals(RosterForm(restored, session, "N1").weekly), expected)
        self.assertFalse(dated_totals(RosterForm(restored, session, "N2").weekly))
        sections = json.loads(self.ui.render())["sections"]
        panel = next(section for section in sections if section["heading"] == PENDING)
        self.assertEqual(panel["lines"][:len(expected)], expected)
        self.assertFalse(restored.appointments(session))

    def test_demand_totals_do_not_count_dates_hidden_by_expiry(self):
        self.form().apply(self.ui, self.refs, save=False, weekday=0)
        self.practice.verify()
        session = self.practice.login("lea")
        self.practice.accounts.add_login(session._actor, PRACTICE, "facility", "group-N1", site="N1",
                                         evidence="shift", operations=("roster", "coordinate", "schedule"),
                                         expires_at=NOW + timedelta(days=1))
        form = RosterForm(self.practice, session, "N1")
        self.assertEqual(dated_totals(form.weekly), [
            "Pending by date · 3 visits · 45 patient minutes at submission. No time is reserved.",
            "Mon Jan 04 · 3 visits · 45 patient minutes",
        ])
        self.assertEqual(len(self.form().weekly), 9)

    def test_every_four_weeks_is_not_calendar_monthly_and_survives_restart(self):
        label = "Every 4 weeks · Mon Jan 04, Mon Feb 01, Mon Mar 01"
        before = demand(self.practice)
        dict(self.form().choices(self.ui))[label](self.refs)
        self.assertIn("9 requests at four-week intervals", self.ui.message)
        restored = Practice(self.path)
        session = restored.login("maya")
        form = RosterForm(restored, session, "N1")
        expected = {(ref, NOW.date() + timedelta(days=d)) for ref in self.refs for d in (0, 28, 56)}
        self.assertEqual({(r.resident, r.day) for r in form.weekly}, expected)
        self.assertEqual(sum(r.minutes for r in form.weekly), 135)
        self.assertEqual(len(Planner(restored, session).weekly_requests()), 9)
        self.assertFalse(restored.appointments(session))
        self.assertEqual(demand(restored), before)

    def test_last_four_week_date_is_checked_for_each_resident_before_writing(self):
        form = self.form()
        label = "Every 4 weeks · Wed Jan 06, Wed Feb 03, Wed Mar 03"
        submit = dict(form.choices(self.ui))[label]
        period = self.practice.roster.active_periods(PRACTICE, "group-N1", "N1", self.refs)["N1-4"]
        self.practice.roster.discharge("early", period, at=NOW + timedelta(days=57))
        with self.assertRaises(Held):
            submit(self.refs)
        current = self.form()
        self.assertFalse(current.weekly)
        self.assertEqual(current.draft, form.draft)
        choices = dict(current.choices(self.ui))
        self.assertNotIn(label, choices)
        self.assertIn("Request 3 Wednesdays", choices)

    def test_fortnightly_friday_requests_survive_restart_and_keep_individual_dates(self):
        label = "Every 2 weeks · Fri Jan 08, Fri Jan 22, Fri Feb 05"
        form = self.form()
        choices = dict(form.choices(self.ui))
        self.assertIn("Every 2 weeks · Mon Jan 04, Mon Jan 18, Mon Feb 01", choices)
        self.assertIn("Every 2 weeks · Wed Jan 06, Wed Jan 20, Wed Feb 03", choices)
        choices[label](self.refs)
        self.assertIn("9 requests at two-week intervals", self.ui.message)
        restored = Practice(self.path)
        ui = FlutterPortal(restored)
        ui.sign_in("maya")
        ui.facility("N1")
        current = RosterForm(restored, ui.session, "N1")
        expected = {(ref, NOW.date() + timedelta(days=d)) for ref in self.refs for d in (4, 18, 32)}
        self.assertEqual({(r.resident, r.day) for r in current.weekly}, expected)
        self.assertTrue(all("On-demand" in r.label() for r in current.weekly))
        ui.withdraw_request(current, current.weekly[3])
        remaining = RosterForm(restored, ui.session, "N1").weekly
        self.assertEqual(remaining, current.weekly[:3] + current.weekly[4:])
        self.assertFalse(restored.appointments(ui.session))

    def test_fortnightly_last_date_lost_before_submission_preserves_all_residents(self):
        label = "Every 2 weeks · Wed Jan 06, Wed Jan 20, Wed Feb 03"
        form = self.form()
        submit = dict(form.choices(self.ui))[label]
        period = self.practice.roster.active_periods(PRACTICE, "group-N1", "N1", self.refs)["N1-4"]
        self.practice.roster.discharge("transfer", period, at=NOW + timedelta(days=29))
        with self.assertRaises(Held):
            submit(self.refs)
        current = self.form()
        self.assertFalse(current.weekly)
        self.assertEqual(form.draft, current.draft)
        self.assertNotIn(label, dict(current.choices(self.ui)))

    def test_invalid_intervals_do_not_consume_the_draft(self):
        form = self.form()
        for options in (dict(every_weeks=3), dict(every_weeks=True), dict(every_weeks=4.0),
                        dict(every_weeks=4, single_date=NOW.date()), dict(every_weeks=4, weekday=TWICE_WEEKLY)):
            with self.assertRaises(Held):
                form.apply(self.ui, self.refs, save=False, **{"weekday": 0, **options})
        self.assertFalse(self.form().weekly)
        self.assertEqual(self.form().draft, form.draft)

    def test_twice_weekly_includes_overflow_and_preserves_the_other_occurrences(self):
        before = demand(self.practice)
        dict(self.form().choices(self.ui))["Request Mondays and Wednesdays for 3 weeks"](self.refs)
        self.assertIn("18 requests over three weeks", self.ui.message)
        restored = Practice(self.path)
        user = FlutterPortal(restored)
        user.sign_in("maya")
        user.facility("N1")
        form = RosterForm(restored, user.session, "N1")
        expected = {(ref, day) for ref in self.refs for day in (4, 6, 11, 13, 18, 20)}
        self.assertEqual({(r.resident, r.day.day) for r in form.weekly}, expected)
        self.assertEqual(len(form.weekly), 18)
        self.assertEqual(sum(r.minutes for r in form.weekly), 270)
        row = form.weekly[0]
        friday = NOW.date() + timedelta(days=4)
        self.assertEqual(row.destinations, (friday,))
        with self.assertRaises(Held):
            user.move_request(form, row, NOW.date() + timedelta(days=2))
        user.move_request(form, row, friday)
        next_form = RosterForm(restored, user.session, "N1")
        moved = next(r for r in next_form.weekly if r.day == friday)
        user.withdraw_request(next_form, moved)
        remaining = RosterForm(restored, user.session, "N1").weekly
        self.assertEqual({(r.resident, r.day.day) for r in remaining}, expected - {(row.resident, 4)})
        self.assertEqual(demand(restored), before)
        self.assertFalse(restored.appointments(user.session))

    def test_final_wednesday_rechecked_for_every_resident_before_writing(self):
        form = self.form()
        choices = dict(form.choices(self.ui))
        period = self.practice.roster.active_periods(PRACTICE, "group-N1", "N1", self.refs)["N1-4"]
        self.practice.roster.discharge("early", period, at=NOW + timedelta(days=15))
        with self.assertRaises(Held):
            choices["Request Mondays and Wednesdays for 3 weeks"](self.refs)
        with self.assertRaises(Held):
            form.apply(self.ui, self.refs, save=False, weekday=TWICE_WEEKLY, single_date=NOW.date())
        current = self.form()
        self.assertFalse(current.weekly)
        self.assertEqual(current.draft, form.draft)
        fresh = dict(current.choices(self.ui))
        self.assertNotIn("Request Mondays and Wednesdays for 3 weeks", fresh)
        self.assertIn("Request 3 Mondays", fresh)

    def test_request_one_date_per_resident_then_move_one_after_restart(self):
        before = demand(self.practice)
        panel = json.loads(self.ui.render())["sections"][0]
        key = next(a["key"] for a in panel["actions"] if a["label"] == "Request only Wed Jan 06")
        self.ui.act(key, self.refs)
        self.assertIn("Jan 06", self.ui.message)
        restored = Practice(self.path)
        ui = FlutterPortal(restored)
        ui.sign_in("maya")
        ui.facility("N1")
        form = RosterForm(restored, ui.session, "N1")
        self.assertFalse(form.draft.residents)
        self.assertEqual([(r.resident, r.day.day) for r in form.weekly], [(ref, 6) for ref in self.refs])
        self.assertEqual(sum(r.minutes for r in form.weekly), 45)
        ui.move_request(form, form.weekly[0], NOW.date() + timedelta(days=4))
        current = RosterForm(restored, ui.session, "N1")
        self.assertEqual([r.day.day for r in current.weekly], [6, 6, 8])
        ui.withdraw_request(current, current.weekly[-1])
        self.assertIn(self.refs[0], RosterForm(restored, ui.session, "N1").available)
        self.assertEqual(demand(restored), before)
        self.assertFalse(restored.appointments(restored.login("maya")))

    def test_single_later_date_survives_restart_without_creating_a_series(self):
        form = self.form()
        dict(form.choices(self.ui))["Choose a later date"](self.refs)
        later = dict(self.form().choices(self.ui))
        self.assertNotIn("Request only Mon Jan 04", later)
        self.assertIn("Request only Wed Jan 13", later)
        self.assertIn("Request only Fri Mar 05", later)
        later["First week and repeat options"](self.refs)
        form = self.form()
        self.assertNotIn("Request only Fri Mar 05", dict(form.choices(self.ui)))
        dict(form.choices(self.ui))["Choose a later date"](self.refs)
        dict(form.choices(self.ui))["Request only Fri Mar 05"](self.refs)
        restored = Practice(self.path)
        current = RosterForm(restored, restored.login("maya"), "N1")
        self.assertEqual([(row.resident, row.day) for row in current.weekly],
                         [(ref, NOW.date() + timedelta(days=60)) for ref in self.refs])
        self.assertFalse(current.draft.residents)

    def test_changed_selection_survives_date_navigation_without_saving(self):
        for ui in (PortalUI(self.practice), self.ui):
            ui.sign_in("maya")
            ui.facility("N1")
            form = RosterForm(self.practice, ui.session, "N1")
            dict(form.choices(ui))["Choose a later date"](self.refs[:1])
            page = ui.render()
            if ui is self.ui:
                choices = json.loads(page)["sections"][0]["choices"]
                self.assertEqual([r["ref"] for r in choices if r["checked"]], self.refs[:1])
            else:
                self.assertIn('value="N1-2" checked', page)
                self.assertNotIn('value="N1-3" checked', page)
            self.assertEqual(self.form().draft, form.draft)
        form = self.form()
        form.apply(self.ui, form.checked(self.ui), save=True)
        self.assertEqual(list(self.form().draft.residents), self.refs[:1])
        self.assertFalse(self.form().weekly)

    def test_empty_selection_stays_empty_on_repeated_date_submission(self):
        ui = PortalUI(self.practice)
        ui.sign_in("maya")
        ui.facility("N1")
        form = RosterForm(self.practice, ui.session, "N1")
        dict(form.choices(ui))["Choose a later date"](self.refs)
        for _ in range(2):
            current = RosterForm(self.practice, ui.session, "N1")
            dict(current.choices(ui))["Request only Mon Feb 01"]([])
            self.assertNotIn('" checked>', ui.render())
            self.assertEqual(self.form().draft, form.draft)
            self.assertFalse(self.form().weekly)

    def test_newer_shared_draft_supersedes_local_edits(self):
        dict(self.form().choices(self.ui))["Choose a later date"](self.refs[:1])
        other = FlutterPortal(self.practice)
        other.sign_in("maya")
        other.facility("N1")
        RosterForm(self.practice, other.session, "N1").apply(other, self.refs[1:], save=True)
        self.assertEqual(list(self.form().checked(self.ui)), self.refs[1:])

    def test_later_dates_require_the_saved_selection_and_current_service(self):
        form = self.form()
        browse = dict(form.choices(self.ui))["Choose a later date"]
        browse(self.refs[:1])
        self.assertIn("Save the changed selection", self.ui.message)
        self.assertNotIn("Request only Mon Feb 01", dict(form.choices(self.ui)))
        browse(self.refs)
        submit = dict(form.choices(self.ui))["Request only Mon Feb 01"]
        for offset in (9, 21, 63):
            with self.assertRaises(Held):
                form.apply(self.ui, self.refs, save=False, weekday=0, single_date=NOW.date() + timedelta(days=offset))
        period = self.practice.roster.active_periods(PRACTICE, "group-N1", "N1", self.refs)["N1-4"]
        self.practice.roster.discharge("early", period, at=NOW + timedelta(days=22))
        with self.assertRaises(Held):
            submit(self.refs)
        fresh = self.form()
        self.assertEqual(fresh.draft, form.draft)
        self.assertFalse(fresh.weekly)
        self.assertNotIn("Request only Mon Feb 01", dict(fresh.choices(self.ui)))

    def test_single_request_checks_its_own_date_and_preserves_draft_on_rejection(self):
        form = RosterForm(self.practice, self.practice.login("maya"), "N1")
        period = self.practice.roster.active_periods(PRACTICE, "group-N1", "N1", self.refs)["N1-3"]
        self.practice.roster.discharge("leave", period, at=NOW + timedelta(days=3))
        for offset in (1, 4, 7):
            with self.assertRaises(Held):
                form.apply(self.ui, self.refs, save=False, weekday=4, single_date=NOW.date() + timedelta(days=offset))
        self.assertFalse(self.form().weekly)
        current = self.form()
        self.assertEqual(current.draft.residents, tuple(self.refs))
        commands = {name for name, _ in current.choices(self.ui)}
        self.assertIn("Request only Mon Jan 04", commands)
        self.assertIn("Request only Wed Jan 06", commands)
        self.assertNotIn("Request only Fri Jan 08", commands)
        self.assertFalse(any(name.startswith("Request 3") for name in commands))
        current.apply(self.ui, self.refs, save=False, weekday=2, single_date=NOW.date() + timedelta(days=2))
        self.assertEqual(len(self.form().weekly), 3)
        form.apply(self.ui, self.refs, save=False, weekday=0, single_date=NOW.date())
        self.assertIn("latest selection", self.ui.message)
        self.assertEqual([r.day.day for r in self.form().weekly], [6, 6, 6])

    def test_shortened_admission_allows_replacement_without_reviving_original_after_restart(self):
        ref = "N1-3"
        self.form().apply(self.ui, [ref], save=True)
        dict(self.form().choices(self.ui))["Request only Fri Jan 08"]([ref])
        original, = self.form().weekly
        period = self.practice.roster.active_periods(PRACTICE, "group-N1", "N1", [ref])[ref]
        self.practice.roster.discharge("leave", period, at=NOW + timedelta(days=3))
        self.form().apply(self.ui, [ref], save=True)
        dict(self.form().choices(self.ui))["Request only Wed Jan 06"]([ref])
        restored = Practice(self.path)
        current, = RosterForm(restored, restored.login("maya"), "N1").weekly
        self.assertEqual((current.resident, current.day.day), (ref, 6))
        with restored.connection() as db:
            row, = db.execute("SELECT * FROM superseded_weekly_requests")
            self.assertEqual((row["day"], row["revision"]), (original.day.isoformat(), original.revision))
            self.assertTrue(row["superseded_by"] and row["superseded_at"])

    def test_expired_coordinator_visibility_cannot_supersede_in_service_requests(self):
        self.form().apply(self.ui, self.refs, save=False, weekday=4)
        self.practice.verify()
        session = self.practice.login("lea")
        self.practice.accounts.add_login(session._actor, PRACTICE, "facility", "group-N1", site="N1",
                                         evidence="shift", operations=("roster", "coordinate", "schedule"),
                                         expires_at=NOW + timedelta(days=1))
        form = RosterForm(self.practice, session, "N1")
        args = session, form.selection
        queue = self.practice.requests
        draft = queue.save_draft(*args, ("N1-2",), revision=form.draft.revision)
        with self.assertRaises(Held):
            queue.submit_weekly(*args, draft, 0, {"N1-2": 15}, single_date=NOW.date())
        with self.practice.connection() as db:
            self.assertFalse(db.execute("SELECT 1 FROM superseded_weekly_requests").fetchone())
        self.assertEqual(len(self.form().weekly), 9)

    def test_expiry_limits_date_actions_without_requiring_provider_coverage(self):
        self.practice.verify()
        session = self.practice.login("lea")
        self.practice.accounts.add_login(session._actor, PRACTICE, "facility", "group-N1", site="N1",
                                         evidence="shift", operations=("roster", "coordinate", "schedule"),
                                         expires_at=NOW + timedelta(days=4, hours=1, minutes=15))
        form = RosterForm(self.practice, session, "N1")
        commands = dict(form.choices(self.ui))
        self.assertNotIn("Request 3 on-demand Fridays", commands)
        commands["Request only Fri Jan 08"](self.refs)
        self.assertEqual([r.day.day for r in self.form().weekly], [8, 8, 8])

    def test_every_date_including_overflow_survives_restart_without_booking(self):
        before = demand(self.practice)
        panel = json.loads(self.ui.render())["sections"][0]
        key = next(a["key"] for a in panel["actions"] if a["label"] == "Request 3 Mondays")
        self.ui.act(key, self.refs)
        self.assertIn(PENDING, self.ui.render())
        restored = Practice(self.path)
        form = RosterForm(restored, restored.login("maya"), "N1")
        self.assertFalse(form.draft.residents or form.available)
        expected = {(ref, day) for ref in self.refs for day in (4, 11, 18)}
        self.assertEqual({(r.resident, r.day.day) for r in form.weekly}, expected)
        self.assertEqual(len(form.weekly), 9)
        self.assertEqual(sum(r.minutes for r in form.weekly), 135)
        self.assertFalse(RosterForm(restored, restored.login("maya"), "N2").weekly)
        planner = Planner(restored, restored.login("maya"))
        self.assertEqual(len(planner.weekly_requests()), 9)
        self.assertEqual(demand(restored), before)
        self.assertEqual(len(planner.snapshot().visits), 4)
        self.assertFalse(planner.history())
        self.assertFalse(restored.appointments(restored.login("maya")))

    def test_changed_or_replayed_selection_does_not_overwrite_newer_work(self):
        form = self.form()
        other = RosterForm(self.practice, self.practice.login("maya"), "N1")
        form.apply(self.ui, ["N1-3"], save=False, weekday=4)
        self.assertIn("Save the changed selection", self.ui.message)
        self.assertFalse(other.weekly)
        form.apply(self.ui, self.refs, save=False, weekday=4)
        other.apply(self.ui, self.refs, save=False, weekday=0)
        self.assertIn("latest selection", self.ui.message)
        current = self.form()
        self.assertEqual(len(current.weekly), 9)
        self.assertEqual({r.day.day for r in current.weekly}, {8, 15, 22})
        self.assertTrue(all("On-demand" in row.label() for row in current.weekly))

    def test_recheck_during_resolution_preserves_concurrent_draft(self):
        form = self.form()
        other = RosterForm(self.practice, self.practice.login("maya"), "N1")

        def delayed(period):
            if period.resident == "N1-4":
                other.apply(self.ui, ["N1-2"], save=True)
            return self.practice._need(period)

        self.practice.requests.resolve = delayed
        with self.assertRaises(DraftConflict):
            form.apply(self.ui, self.refs, save=False, weekday=0)
        current = self.form()
        self.assertEqual(current.draft.residents, ("N1-2",))
        self.assertFalse(current.weekly)

    def test_new_estimate_or_short_admission_keeps_the_whole_draft(self):
        form = self.form()
        planner = Planner(self.practice, self.practice.login("maya"))
        for i in range(3):
            planner.closeout("N1", i)
        form.apply(self.ui, self.refs, save=False, weekday=4)
        self.assertIn("Estimates changed", self.ui.message)
        periods = self.practice.roster.active_periods(PRACTICE, "group-N1", "N1", ("N1-4",))
        self.practice.roster.discharge("ending", periods["N1-4"], at=NOW + timedelta(days=9))
        with self.assertRaises(Held):
            self.form().apply(self.ui, self.refs, save=False, weekday=0)
        current = self.form()
        self.assertEqual(list(current.draft.residents), self.refs)
        self.assertFalse(current.weekly)

    def test_same_visit_fits_at_exact_admission_and_membership_end(self):
        self.form().apply(self.ui, ["N1-2"], save=True)
        end = NOW + timedelta(days=14, hours=1, minutes=15)
        periods = self.practice.roster.active_periods(PRACTICE, "group-N1", "N1", ("N1-2",))
        self.practice.roster.discharge("ending", periods["N1-2"], at=end)
        self.practice.verify()
        session = self.practice.login("lea")
        self.practice.accounts.add_login(session._actor, PRACTICE, "facility", "group-N1", site="N1",
                                         evidence="temporary", operations=("roster", "coordinate", "schedule"),
                                         expires_at=end)
        form = RosterForm(self.practice, session, "N1")
        self.assertIn("Mon Jan 04, Mon Jan 11, Mon Jan 18 · Fits approved capacity.", " ".join(weekly_preview(form)))
        form.apply(self.ui, ["N1-2"], save=False, weekday=0)
        self.assertEqual(len(RosterForm(self.practice, session, "N1").weekly), 3)
        self.assertEqual(len(self.form().weekly), 3)

    def test_hidden_dates_still_block_duplicate_one_off_requests(self):
        self.form().apply(self.ui, self.refs, save=False, weekday=4)
        self.practice.verify()
        session = self.practice.login("lea")
        self.practice.accounts.add_login(session._actor, PRACTICE, "facility", "group-N1", site="N1",
                                         evidence="short", operations=("roster", "coordinate", "schedule"),
                                         expires_at=NOW + timedelta(days=1))
        form = RosterForm(self.practice, session, "N1")
        self.assertFalse(form.weekly)
        self.assertFalse(form.available)
        with self.assertRaises(Held):
            form.apply(self.ui, ["N1-2"], save=False)
        with self.assertRaises(Held):
            self.practice.requests.submit(session, form.selection, ("N1-2",))
        self.assertFalse(self.practice.requests.current(session, form.selection).requests)
        self.assertEqual(len(self.form().weekly), 9)

    def test_initial_demand_blocks_a_series_only_for_its_original_admission(self):
        queue = self.practice.requests
        form = self.form()
        args = self.ui.session, form.selection
        draft = queue.save_draft(*args, ("N1-1",), revision=form.draft.revision)
        with self.assertRaises(Held):
            queue.submit_weekly(*args, draft, 0, {"N1-1": 15})
        self.assertEqual(queue.draft(*args), draft)
        self.assertFalse(queue.weekly_state(*args)[0])

        roster = self.practice.roster
        scope = PRACTICE, "group-N1", "N1"
        original = roster.active_periods(*scope, ("N1-1",))["N1-1"]
        roster.discharge("ended", original, at=NOW + timedelta(hours=2))
        later = NOW + timedelta(days=1)
        roster.admit("returned", ServicePeriod(*scope, "N1-1", later))
        roster._clock = lambda: later
        self.assertNotIn("N1-1", demand(self.practice))
        fresh = queue.save_draft(*args, ("N1-1",), revision=queue.draft(*args).revision)
        queue.submit_weekly(*args, fresh, 0, {"N1-1": 15})
        self.assertEqual(len(queue.weekly_state(*args)[0]), 3)

    def test_weekly_submission_cannot_duplicate_an_existing_one_off(self):
        self.form().apply(self.ui, [], save=True)
        form = self.form()
        form.apply(self.ui, ["N1-3"], save=False)
        queue = self.practice.requests
        args = self.ui.session, form.selection
        draft = queue.save_draft(*args, ("N1-2", "N1-3"), revision=queue.draft(*args).revision)
        with self.assertRaises(Held):
            queue.submit_weekly(*args, draft, 0, {"N1-2": 15, "N1-3": 15})
        self.assertFalse(self.form().weekly)

    def test_another_store_with_the_same_role_cannot_access_the_review_queue(self):
        self.form().apply(self.ui, self.refs, save=False, weekday=4)
        with TemporaryDirectory() as folder:
            unrelated = Practice(folder)
            with self.assertRaises(PermissionError):
                Planner(self.practice, unrelated.login("maya")).weekly_requests()

    def test_changes_of_role_or_resident_service_are_rechecked(self):
        form = self.form()
        select_role(self.ui.session, "facility", "N2")
        with self.assertRaises(PermissionError):
            form.apply(self.ui, self.refs, save=False, weekday=4)
        self.form().apply(self.ui, self.refs, save=False, weekday=4)
        planner = Planner(self.practice, self.practice.login("maya"))
        self.assertEqual(len(planner.weekly_requests()), 9)
        periods = self.practice.roster.active_periods(PRACTICE, "group-N1", "N1", ("N1-2",))
        self.practice.roster.discharge("ending", periods["N1-2"], at=NOW + timedelta(days=5))
        self.assertEqual(len(planner.weekly_requests()), 7)
        self.assertEqual(len(self.form().weekly), 7)
        select_role(planner.session, "facility", "N1")
        with self.assertRaises(PermissionError):
            planner.weekly_requests()
