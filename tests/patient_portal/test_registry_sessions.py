"""Behavior at the boundary between the portal and the installed schedule."""

from contextlib import ExitStack
from datetime import datetime
from importlib import import_module
from types import SimpleNamespace
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch
from zoneinfo import ZoneInfo

import open_practice
import open_practice.registry as registry
from open_practice.patient_portal.workflows import Held, Portal, SlotTaken
from synthetic_site import STAFF, Site


with patch.dict(vars(open_practice)), patch.dict(vars(registry)), patch.dict("sys.modules", {"frappe": Mock()}):
    owner = import_module("open_practice.patient_portal.registry_sessions")
    store = import_module("t026_store")


class Record(dict):
    __getattr__ = dict.__getitem__


class DeskBooking(TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.api = Mock()
        self.api.conf = {"open_practice_portal_schedule": "practice"}
        stack.enter_context(patch.object(owner.sessions, "frappe", self.api))
        self.api.db.get_value.side_effect = lambda table, *a, **k: (
            "America/Denver" if table == "Registry Practice" else "office"
        )
        self.api.db.get_values.return_value = []
        stack.enter_context(patch.object(owner, "frappe", self.api))
        stack.enter_context(patch.object(owner.desk, "enabled", return_value=True))
        self.activity = stack.enter_context(patch.object(owner.lifecycle, "allows_activity", return_value=True))
        self.clinicians = owner.sessions._clinicians
        self.providers = stack.enter_context(patch.object(owner.sessions, "_clinicians", return_value=[
            {"provider_id": "person", "label": "Example Clinician", "raw_label": "Example Clinician"},
        ]))
        self.location_rows = owner.sessions._location_rows
        self.locations = stack.enter_context(patch.object(
            owner.sessions, "_location_rows", return_value=[Record(location_id="clinic", label="West")],
        ))
        self.db = Mock(practice="practice")
        self.db.appointment.return_value = "original"
        self.db.linked_appointments.return_value = set()
        self.schedule = owner.RegistrySchedule(self.db, {
            "s": owner.Publication("person", "clinic", "in-person"),
        })
        self.patient = dict(id="alice", practice="practice", office="office")
        start = int(datetime(2030, 1, 2, 9, 0, tzinfo=ZoneInfo("America/Denver")).timestamp())
        self.offer = dict(id="s", practice="practice", office="office", zone="America/Denver",
                          clinician="Example Clinician", location="West", starts=start, ends=start + 900)
        self.row = Record(name="original", stage="scheduled", events='[{"stage":"scheduled"}]',
                          **self.schedule._booking(self.patient, self.offer))
        self.visit = dict(self.offer, thread="thread", state="confirmed", eligible=1)

    def test_shared_capacity_respects_both_visit_lengths_and_touching_endpoints(self):
        for existing, proposed, slot, free in (
            (30, 15, "09:20", False), (30, 15, "09:30", True),
            (15, 30, "08:40", False), (15, 30, "08:30", True),
            (15, 180, "06:05", False), (15, 180, "06:00", True),
        ):
            with self.subTest(existing=existing, proposed=proposed, slot=slot):
                self.api.db.get_values.return_value = [Record(self.row, portal_minutes=existing)]
                candidate = dict(self.row, registry_patient="other", slot=slot, portal_minutes=proposed)
                self.assertEqual(owner.sessions.capacity_available(self.api.db, candidate), free)

    def check(self, **changes):
        self.schedule.available(self.patient, {**self.offer, **changes}, "", override=False)

    def test_current_practice_clinician_location_patient_and_wall_time(self):
        self.check()
        self.providers.assert_called_once_with("practice", selected="person")
        self.locations.assert_called_once_with("office", selected="clinic")
        self.activity.assert_called_once_with("practice", "alice", "2030-01-02", office="office")
        for change in (dict(id="other"), dict(practice="other"), dict(office="other"), dict(zone="UTC"),
                       dict(starts=self.offer["starts"] + 1), dict(ends=self.offer["ends"] + 1),
                       dict(location="East"), dict(clinician="Someone else")):
            with self.subTest(change=change), self.assertRaises(Held):
                self.check(**change)
        for call in (self.providers, self.locations, self.activity):
            old = call.return_value
            call.return_value = None if call == self.activity else []
            with self.assertRaises(Held):
                self.check()
            call.return_value = old

    def test_move_rechecks_desk_site_after_stale_location_list(self):
        db = self.api.db
        db.sql.return_value = [Record(location_id="clinic", label="West", kind="clinic")]
        self.locations.side_effect = self.location_rows
        original = db.get_value.side_effect
        current = Record(archived=0, kind="clinic", label="West")

        def read(table, filters, fields, **options):
            if table == owner.sessions.SESSION_LOCATION:
                self.assertEqual(filters, {"office": "office", "facility": "clinic"})
                self.assertTrue(options["for_update"])
                return "clinic-link"
            if table == owner.desk.FACILITY:
                self.assertEqual(filters, "clinic")
                self.assertTrue(options["for_update"])
                return current
            return original(table, filters, fields, **options)

        db.get_value.side_effect = read
        self.schedule.available(self.patient, self.offer, "thread", override=False)
        for change in (dict(archived=1), dict(label="East"), dict(kind="alf")):
            current = Record(archived=0, kind="clinic", label="West")
            current.update(change)
            with self.subTest(change=change), self.assertRaises(Held):
                self.schedule.available(self.patient, self.offer, "thread", override=False)
        db.get_values.assert_called_once()  # Only the original, current site reached capacity.
        db.set_value.assert_not_called()
        self.db.bind.assert_not_called()

    def test_setup_and_registered_alf_use_current_location_before_staff_or_patient_write(self):
        db = self.api.db
        self.locations.side_effect = self.location_rows
        self.api.QueryTimeoutError = TimeoutError
        original = db.get_value.side_effect
        site = Record(location_id="clinic", label="West", kind="clinic")
        link = Record(setup_source="setup", alf_key="", alf_label="")
        current = [("West",)]

        def read(table, filters, fields, **options):
            if table != owner.sessions.SESSION_LOCATION:
                return original(table, filters, fields, **options)
            self.assertTrue(options["for_update"])
            if "facility" in filters:
                return None
            self.assertEqual(filters, {"office": "office", "name": "clinic"})
            return link

        def locations(sql, params, **options):
            if "UNION ALL" in sql:
                return [site]
            self.assertEqual(params, ("office", "setup", owner.sessions.CONNECTED))
            self.assertIn("practice.primary_office = office.name", sql)
            self.assertIn("setup.connection_status = %s", sql)
            self.assertTrue(sql.endswith("FOR UPDATE NOWAIT"))
            if current is None:
                raise TimeoutError
            return current

        def held():
            with self.assertRaises(Held):
                self.schedule.available(self.patient, self.offer, "thread", override=False)
            payload = dict(practice_id="practice", office_id="office", patient_id="alice", provider_id="person",
                           location_id="clinic", mode="in-person", day="2030-01-02", time="09:00")
            with patch.object(owner.sessions, "_scope", return_value=("office", "staff")), \
                    self.assertRaises(owner.sessions.ApiFault) as fault:
                owner.sessions.book_session(payload, "practice", "request")
            self.assertEqual(fault.exception.status, 404)

        db.get_value.side_effect = read
        db.sql.side_effect = locations
        self.check()
        for current in ([], [("East",)], None):
            with self.subTest(setup=current):
                held()  # Disconnected or unbound, renamed, or busy.
        link.update(setup_source="", alf_key="key", alf_label="West")
        held()  # Changed kind.
        site.update(kind="alf")
        self.check()
        link.update(alf_label="East")
        held()
        link.update(alf_label="West", alf_key="")
        held()
        self.assertEqual(db.get_values.call_count, 2)
        db.set_value.assert_not_called()
        self.db.bind.assert_not_called()

    def test_refuse_ambiguous_wall_minutes(self):
        for fold in (0, 1):
            stamp = int(datetime(2030, 11, 3, 1, 15, tzinfo=ZoneInfo("America/Denver"), fold=fold).timestamp())
            with self.assertRaises(Held):
                self.check(starts=stamp, ends=stamp + 900)

    def test_include_staff_visits_at_other_sites_and_preserve_boundaries(self):
        other = Record(self.row, registry_patient="bob", location="east", mode="telemedicine")
        self.api.db.get_values.return_value = [other]
        for minute in ("08:46", "09:00", "09:14", "unknown"):
            other["slot"] = minute
            with self.subTest(minute=minute), self.assertRaises(SlotTaken):
                self.check()
        for minute in ("08:45", "09:15"):
            other["slot"] = minute
            self.check()
        other.update(slot="09:05", registry_provider="another")
        self.check()
        other.update(registry_patient="alice")
        with self.assertRaises(SlotTaken):
            self.schedule.available(self.patient, self.offer, "", override=True)
        other.update(stage="cancelled")
        self.check()

    def test_never_adopt_an_existing_desk_record_or_retire_on_save_failure(self):
        later = dict(self.offer, starts=self.offer["starts"] + 900, ends=self.offer["ends"] + 900)
        with patch.object(owner.desk, "save_session_booking", return_value="staff-appointment") as save, \
                patch.object(owner.desk, "_one", return_value=self.row), \
                patch.object(self.schedule, "retire") as retire:
            with self.assertRaises(Held):
                self.schedule.save(self.patient, "thread", later, self.visit)
            save.assert_called_once()
            retire.assert_not_called()
            self.db.bind.assert_not_called()

    def test_stale_or_different_owner_record_cannot_authorize_visit_tools(self):
        with patch.object(owner.desk, "_one", return_value=self.row) as read:
            self.schedule.verify(self.patient, self.visit)
            for field in ("name", "registry_patient", "registry_provider", "registry_practice", "registry_office",
                          "location", "day", "slot", "stage", "mode", "visit_type"):
                read.return_value = Record(self.row, **{field: "different"})
                with self.subTest(field=field), self.assertRaises(Held):
                    self.schedule.verify(self.patient, self.visit)
            read.return_value = None
            with self.assertRaises(Held):
                self.schedule.verify(self.patient, self.visit)

    def test_check_in_prevents_late_cancellation_or_acknowledgment(self):
        self.row.update(stage="available", events='[{"stage":"scheduled"},{"stage":"available"}]')
        with patch.object(owner.desk, "_one", return_value=self.row):
            self.schedule.verify(self.patient, self.visit)
            self.assertFalse(self.visit["eligible"])
            self.assertEqual(self.visit["state"], "available")
            with self.assertRaises(Held):
                self.schedule.retire(self.visit, "approved")
        self.api.db.set_value.assert_not_called()

    def test_scope_is_explicit_even_when_the_staff_desk_is_enabled(self):
        self.assertTrue(owner.sessions.shared_schedule("practice"))
        self.assertFalse(owner.sessions.shared_schedule("elsewhere"))
        self.api.conf.clear()
        self.assertFalse(owner.sessions.shared_schedule("practice"))
        with self.assertRaises(Held):
            self.schedule.reconcile(self.patient, 100)
        self.db.execute.assert_not_called()
        with self.assertRaises(Held):
            self.check()

    def test_elapsed_capacity_on_denver_clock_changes(self):
        db = self.api.db
        booking = self.schedule._booking(self.patient, self.offer)
        booking.update(day="2030-03-10")
        for entry, existing, available in (
            ("01:55", "03:00", False), ("03:00", "01:55", False),
            ("01:45", "03:00", True), ("03:00", "01:45", True),
            ("02:10", "03:00", False), ("03:00", "02:10", False),
        ):
            booking.update(slot=entry)
            db.get_values.return_value = [Record(self.row, day=booking["day"], slot=existing,
                                                 registry_patient="other")]
            self.assertEqual(owner.sessions.capacity_available(db, booking, staff=True), available)
        db.get_values.return_value = []
        booking.update(day="2030-11-03", slot="01:30")
        self.assertFalse(owner.sessions.capacity_available(db, booking, staff=True))

    def test_archived_location_or_provider_skips_unlinked_appointment(self):
        self.db.execute.return_value = [self.offer]
        self.api.db.get_values.return_value = [self.row]
        for source in (self.providers, self.locations):
            original = source.return_value
            source.return_value = []
            self.schedule.reconcile(self.patient, 100)
            self.db.bind.assert_not_called()
            source.return_value = original
        self.schedule.reconcile(self.patient, 100)
        self.db.bind.assert_called_once()

    def test_invalid_publication_times_do_not_hide_another_booking(self):
        self.schedule.publications["bad"] = self.schedule.publications["s"]
        self.api.db.get_values.return_value = [self.row]
        for start, end in ((None, 900), (self.offer["starts"], None),
                           (1893617100000, 1893617100900)):
            with self.subTest(start=start, end=end):
                self.db.bind.reset_mock()
                other = dict(self.offer, id="bad", starts=start, ends=end)
                self.db.execute.return_value = [other, self.offer]
                self.schedule.reconcile(self.patient, 100)
                self.db.bind.assert_called_once()
                self.assertEqual(self.db.bind.call_args.args[1], self.row.name)

    def test_invalid_publication_does_not_block_a_valid_desk_match(self):
        stamp = int(datetime(2030, 11, 3, 1, 15, tzinfo=ZoneInfo("America/Denver")).timestamp())
        self.schedule.publications["ambiguous"] = self.schedule.publications["s"]
        other = dict(self.offer, id="ambiguous", starts=stamp, ends=stamp+900)
        self.db.execute.return_value = [other, self.offer]
        self.api.db.get_values.return_value = [self.row]
        self.schedule.reconcile(self.patient, 100)
        self.db.bind.assert_called_once()
        self.assertEqual(self.db.bind.call_args.args[1], self.row.name)

    def test_long_visit_loads_the_adjacent_day(self):
        db = self.api.db
        for start, duration, day, conflict, adjacent, other in (
            ("00:30", 15, "2030-01-01", "23:31", "23:30", 60),
            ("23:30", 60, "2030-01-03", "00:29", "00:30", 15),
        ):
            booking = dict(self.row, slot=start, portal_minutes=duration)
            row = Record(self.row, day=day, slot=conflict, portal_minutes=other, registry_patient="other")
            db.get_values.return_value = [row]
            self.assertFalse(owner.sessions.capacity_available(db, booking))
            self.assertIn(day, db.get_values.call_args.args[1]["day"][1])
            row["slot"] = adjacent
            self.assertTrue(owner.sessions.capacity_available(db, booking))

    def test_overlap_crosses_midnight_and_excludes_the_end(self):
        booking = self.schedule._booking(self.patient, self.offer)
        db = self.api.db
        for start, day, conflict, adjacent in (
            ("00:00", "2030-01-01", "23:46", "23:45"),
            ("23:55", "2030-01-03", "00:09", "00:10"),
        ):
            booking["slot"] = start
            row = Record(self.row, day=day, slot=conflict, registry_office="other", registry_patient="other")
            db.get_values.return_value = [row]
            self.assertFalse(owner.sessions.capacity_available(db, booking, staff=True))
            self.assertIn(day, db.get_values.call_args.args[1]["day"][1])
            self.assertTrue(db.get_values.call_args.kwargs["for_update"])
            row["slot"] = adjacent
            self.assertTrue(owner.sessions.capacity_available(db, booking, staff=True))

    def test_only_staff_can_delegate_same_natural_key_to_the_desk(self):
        booking = self.schedule._booking(self.patient, self.offer)
        db = self.api.db
        db.get_values.return_value = [self.row]
        self.assertFalse(owner.sessions.capacity_available(db, booking))
        self.assertTrue(owner.sessions.capacity_available(db, booking, staff=True))
        for field in ("registry_office", "registry_patient", "location", "mode"):
            other = {**booking, field: "another"}
            self.assertFalse(owner.sessions.capacity_available(db, other, staff=True))
        self.assertTrue(owner.sessions.capacity_available(db, booking, previous="original"))

    def test_attach_only_an_exact_unambiguous_publication_once(self):
        self.db.execute.return_value = [self.offer]
        self.api.db.get_values.return_value = [self.row]
        self.schedule.reconcile(self.patient, 100)
        self.db.bind.assert_called_once()
        thread, name = self.db.bind.call_args.args
        self.assertEqual(name, "original")
        self.assertTrue(thread and thread != name)
        self.assertEqual(self.db.execute.call_args_list[-2].args[1], (thread, None, "s", 100))
        self.assertEqual(self.db.execute.call_args.args[1], (100, "schedule", "alice", "appointment", "linked"))
        self.db.linked_appointments.return_value = {"original"}
        self.schedule.reconcile(self.patient, 101)
        self.db.linked_appointments.return_value = set()
        self.schedule.publications["other"] = self.schedule.publications["s"]
        self.db.execute.return_value = [self.offer, dict(self.offer, id="other")]
        self.schedule.reconcile(self.patient, 102)
        self.db.execute.return_value = [self.offer]
        for field in ("registry_practice", "registry_office", "registry_patient", "registry_provider",
                      "location", "day", "slot", "mode", "visit_type", "stage", "roster"):
            self.api.db.get_values.return_value = [Record(self.row, **{field: "different"})]
            self.schedule.reconcile(self.patient, 103)
        self.db.bind.assert_called_once()

    def test_reconcile_locks_all_matches_once_and_binds_only_missing_appointments(self):
        self.db.execute.return_value = [self.offer]
        refs = [f"desk-{i}" for i in range(20)]
        self.api.db.get_values.return_value = [Record(self.row, name=ref) for ref in refs]
        self.api.local.site = "registry.localhost"
        self.api.conf["registry_bench_acceptance"] = 1
        self.api.db.sql.return_value = [(ref,) for ref in refs[:-1]]
        with patch.object(store, "frappe", self.api):
            self.db.linked_appointments.side_effect = store.Connection("practice").linked_appointments
            self.schedule.reconcile(self.patient, 100)
            self.api.db.sql.assert_called_once()
            query, args = self.api.db.sql.call_args.args
            self.assertIn("appointment IN (", query)
            self.assertTrue(query.endswith("FOR UPDATE"))
            self.assertEqual(args, tuple(refs))
            self.db.bind.assert_called_once()
            self.assertEqual(self.db.bind.call_args.args[1], refs[-1])
            self.api.db.sql.return_value = [(ref,) for ref in refs]
            self.schedule.reconcile(self.patient, 101)
            self.assertEqual(self.api.db.sql.call_count, 2)
            self.db.bind.assert_called_once()
            self.api.db.get_values.return_value = []
            self.schedule.reconcile(self.patient, 102)
            self.assertEqual(self.api.db.sql.call_count, 2)

    def test_linked_visit_with_unknown_end_cannot_be_assumed_historical(self):
        self.schedule._reconciled_at = self.offer["starts"] - 1
        broken = dict(self.visit, thread="broken", ends=None)
        for visits in ([dict(broken)], [dict(self.visit), dict(broken)]):
            with self.subTest(count=len(visits)):
                before = [dict(v) for v in visits]
                with self.assertRaises(Held):
                    self.schedule.verify_many(self.patient, visits)
                self.assertEqual(visits, before)
        cancelled = [dict(broken, state="cancelled")]
        self.schedule.verify_many(self.patient, cancelled)
        self.assertEqual(cancelled, [])

    def test_retired_history_does_not_block_current_appointments(self):
        retired = dict(self.visit, id="past", state="cancelled", thread="old")
        edited = dict(self.visit, state="cancelled", thread="edited")
        visits = [retired, edited, self.visit]
        self.db.appointments.return_value = {"thread": "original", "edited": "prior"}
        self.api.db.get_values.return_value = [
            self.row, Record(self.row, name="prior", slot="10:15"),
        ]
        self.schedule.verify_many(self.patient, visits)
        self.assertEqual(visits, [self.visit])
        self.assertEqual(self.schedule._listed, {"thread": "original"})
        with self.assertRaises(Held):
            self.schedule.verify(self.patient, retired)
        with self.assertRaises(Held):
            self.schedule.verify_many(self.patient, [dict(retired, state="confirmed")])
        only_history = [retired]
        self.schedule.verify_many(self.patient, only_history)
        self.assertEqual(only_history, [])

    def test_past_row_with_invalid_timing_or_stage_is_omitted_without_swallowing_writes(self):
        self.schedule._reconciled_at = self.offer["ends"]
        prior = dict(self.visit, thread="prior", state="cancelled")
        obsolete = dict(self.visit, thread="obsolete", ends=self.offer["ends"] - 60)
        visits = [prior, obsolete, self.visit]
        self.db.appointments.return_value = {"thread": "original", "prior": "desk-old"}
        self.api.db.get_values.return_value = [self.row, Record(self.row, name="desk-old")]
        self.schedule.verify_many(self.patient, visits)
        self.assertEqual(visits, [self.visit])
        progressed = Record(self.row, stage="available", events='[{"stage":"available"}]')
        with patch.object(owner.desk, "_one", return_value=progressed), patch.object(
            self.schedule, "_supersede", side_effect=Held,
        ), self.assertRaises(Held):
            self.schedule.verify_many(self.patient, [dict(self.visit, state="pending")])

    def test_history_batches_occurrence_locks_and_rechecks_each_row(self):
        visits = [dict(self.visit, thread=str(i)) for i in range(20)]
        refs = {v["thread"]: "desk-"+v["thread"] for v in visits}
        self.db.appointments.return_value = refs
        rows = [Record(self.row, name=ref) for ref in refs.values()]
        self.api.db.get_values.return_value = rows
        self.api.db.get_value.reset_mock()
        self.schedule.verify_many(self.patient, visits)
        self.db.appointments.assert_called_once_with("alice", list(refs))
        self.api.db.get_values.assert_called_once()
        self.assertTrue(self.api.db.get_values.call_args.kwargs["for_update"])
        self.assertEqual(self.api.db.get_value.call_count, 1)
        self.schedule.choices(self.patient, [], {thread: "s" for thread in refs})
        self.db.appointment.assert_not_called()
        rows[-1].update(stage="available")
        with self.assertRaises(Held):
            self.schedule.verify_many(self.patient, visits)
        rows[-1].update(events='[{"stage":"available"}]')
        self.schedule.verify_many(self.patient, visits)
        self.assertFalse(visits[-1]["eligible"])
        with patch.object(owner.desk, "_one", return_value=self.row):
            self.schedule.verify(self.patient, self.visit)
        self.db.appointment.assert_called_once_with("thread")

    def test_family_chain_uses_desk_capacity_lifecycle_and_publication_identity(self):
        from open_practice.group_scheduling import Visit
        from open_practice.patient_portal.registry_family_booking import _chains

        self.schedule.publications["other"] = self.schedule.publications["s"]
        first = dict(self.offer, revision=1)
        later = dict(first, id="other", starts=first["ends"], ends=first["ends"] + 900)
        portal = Mock(spec=Portal, schedule=self.schedule)
        portal._published.return_value = [first, later]
        portal._booking_choices_for.side_effect = lambda p, v: Portal._booking_choices_for(portal, p, v)
        people = ("alice", "bob")
        inputs = (portal, tuple(Visit(p, 15) for p in people), [dict(self.patient, id=p) for p in people],
                  [SimpleNamespace(subject=p, id="grant-" + p) for p in people], 10)
        result, = _chains(*inputs)
        self.assertEqual([c.slot for c in result.choices], ["s", "other"])
        self.api.db.get_values.return_value = [self.row]
        self.assertEqual(_chains(*inputs), ())
        self.api.db.get_values.return_value = []
        self.activity.side_effect = lambda practice, patient, *a, **k: patient == "alice"
        self.assertEqual(_chains(*inputs), ())
        self.activity.side_effect = None
        self.schedule.publications["other"] = owner.Publication("second", "clinic", "in-person")
        self.providers.side_effect = lambda practice, selected="person": [
            {"provider_id": selected, "label": "Example Clinician", "raw_label": "Example Clinician"}]
        self.assertEqual(len(portal._booking_choices_for(self.patient, ())[""]), 2)
        self.assertEqual(_chains(*inputs), ())

    def test_capacity_list_batches_days_and_rechecks_under_write_lock(self):
        self.schedule.publications["other"] = self.schedule.publications["s"]
        later = dict(self.offer, id="other", starts=self.offer["starts"] + 900, ends=self.offer["ends"] + 900)
        other_day = dict(later, id="tomorrow", starts=later["starts"] + 86400, ends=later["ends"] + 86400)
        self.schedule.publications["tomorrow"] = self.schedule.publications["s"]
        targets = {"": None, "thread": "original-slot"}
        choices = self.schedule.choices(self.patient, [self.offer, later, other_day], targets)
        self.assertEqual(choices[""], [self.offer, later, other_day])
        self.assertEqual(choices["thread"], choices[""])
        self.assertEqual(self.api.db.get_values.call_count, 2)
        self.assertEqual(self.activity.call_count, 2)
        self.assertEqual(self.providers.call_count, 2)  # One selected lock and one display roster.
        self.assertEqual(self.locations.call_count, 1)
        self.api.db.get_values.return_value = [self.row]
        with self.assertRaises(SlotTaken):
            self.check()
        self.assertEqual(self.api.db.get_values.call_count, 3)
        self.assertEqual(self.providers.call_count, 3)
        self.providers.assert_called_with("practice", selected="person")

    def test_choices_scan_each_offer_once_and_only_exclude_the_moving_source(self):
        targets = {"": None, "move": "old", "other": "another", "same": "s"}
        self.schedule._listed = {"move": "original", "other": "second", "same": "third"}
        second = Record(self.row, name="second", registry_provider="other", slot="09:15")
        self.api.db.get_values.return_value = [self.row, second]
        with patch.object(owner.sessions, "local_booking_minute", wraps=owner.sessions.local_booking_minute) as parse:
            choices = self.schedule.choices(self.patient, [self.offer], targets)
            self.assertEqual(choices, {"": [], "move": [self.offer], "other": [], "same": []})
            self.assertEqual(parse.call_count, 2)
        second.update(slot="09:14")
        self.assertFalse(any(self.schedule.choices(self.patient, [self.offer], targets).values()))
        second.update(stage="cancelled")
        self.row.update(slot="unknown")
        self.assertEqual(self.schedule.choices(self.patient, [self.offer], targets), choices)
        self.row.update(stage="cancelled")
        free = self.schedule.choices(self.patient, [self.offer], targets)
        self.assertEqual(free, {"": [self.offer], "move": [self.offer], "other": [self.offer], "same": []})

    def test_publication_uses_provider_id_even_for_matching_labels(self):
        self.providers.return_value = [{"provider_id": "different", "label": "Example Clinician"}]
        with self.assertRaises(Held):
            self.check()
        self.providers.return_value = [{"provider_id": "person", "label": "Example Clinician"}]
        self.api.db.get_values.return_value = [Record(self.row, registry_provider="other", registry_patient="bob")]
        self.check()

    def test_namesakes_use_distinct_patient_labels_and_locked_provider_ids(self):
        self.schedule.publications["other"] = owner.Publication("second", "clinic", "in-person")
        self.schedule.publications["third"] = owner.Publication("unique", "clinic", "in-person")
        self.api.db.sql.return_value = [
            SimpleNamespace(provider_id=key, legal_name_json='{"single":"'+name+'"}')
            for key, name in (("second", "Example Clinician"), ("person", "Example Clinician"), ("unique", "Dr West"))
        ]
        offers = [self.offer, dict(self.offer, id="other", clinician="Example Clinician (second)"),
                  dict(self.offer, id="third", clinician="Dr West")]
        with patch.object(owner.sessions, "_clinicians", self.clinicians), \
                patch.object(owner.desk, "_one", return_value=self.row):
            displayed = self.schedule.choices(self.patient, offers, {"": None})[""]
            self.assertEqual([row["clinician"] for row in displayed], [
                "Example Clinician (clinician 1)", "Example Clinician (clinician 2)", "Dr West",
            ])
            self.schedule.verify(self.patient, self.visit)
            self.assertEqual(self.visit["clinician"], displayed[0]["clinician"])
            self.assertEqual(offers[1]["clinician"], "Example Clinician (second)")
            self.schedule.available(self.patient, offers[1], "", override=False)
            query, params = self.api.db.sql.call_args.args
            self.assertIn("FOR UPDATE", query)
            self.assertEqual(params["selected"], "second")
            self.api.db.sql.return_value = self.api.db.sql.return_value[1:]
            with self.assertRaises(Held):
                self.schedule.available(self.patient, offers[1], "", override=False)

    def test_same_minute_move_saves_before_retiring_only_the_verified_source(self):
        self.schedule.publications["other"] = owner.Publication("second", "clinic", "in-person")
        replacement = dict(self.offer, id="other", clinician="Dr West")
        self.providers.return_value = [{"provider_id": "second", "label": "Dr West", "raw_label": "Dr West"}]
        self.api.db.get_values.return_value = [self.row]
        self.api.session.user = "synthetic"
        saved = []
        def insert(table, reference, **values):
            self.assertEqual(values["registry_provider"], "second")
            self.api.db.set_value.assert_not_called()
            self.db.bind.assert_not_called()
            saved.append(reference)

        with patch.object(owner.desk, "frappe", self.api), patch.object(owner.desk, "_one", return_value=self.row), \
                patch.object(owner.desk, "_insert", side_effect=insert):
            self.schedule.available(self.patient, replacement, "thread", override=False)
            self.schedule.save(self.patient, "thread", replacement, self.visit)
        self.assertEqual(len(saved), 1)
        self.db.bind.assert_called_once_with("thread", saved[0])
        self.assertEqual(self.api.db.set_value.call_args.args[1], "original")
        self.assertEqual(self.api.db.set_value.call_args.args[2]["stage"], "cancelled")

    def test_same_minute_move_cannot_exclude_another_occurrence_or_checked_in_source(self):
        self.schedule.publications["other"] = owner.Publication("second", "clinic", "in-person")
        replacement = dict(self.offer, id="other", clinician="Dr West")
        other = Record(self.row, name="another", registry_provider="second")
        with patch.object(owner.desk, "frappe", self.api), patch.object(owner.desk, "_insert") as insert, \
                patch.object(owner.desk, "_one", side_effect=[self.row, other]) as read:
            self.api.db.get_values.return_value = [self.row, other]
            with self.assertRaises(Held):
                self.schedule.save(self.patient, "thread", replacement, self.visit)
            read.side_effect = None
            read.return_value = Record(self.row, stage="available", events='[{"stage":"available"}]')
            with self.assertRaises(Held):
                self.schedule.save(self.patient, "thread", replacement, self.visit)
            insert.assert_not_called()
            self.api.db.set_value.assert_not_called()
            self.db.bind.assert_not_called()

    def test_pending_cancellation_superseded_once_on_desk_progression(self):
        for first in ("visits", "staff", "retry"):
            with self.subTest(first=first), TemporaryDirectory() as root:
                site = Site(root)
                site.change("DELETE FROM visits WHERE id='history'")
                epoch = site.enroll()
                _, key = site.call("book", epoch, "one", "first")
                self.assertEqual(site.call("cancel", epoch, "review", key, 1), ("pending", key))
                self.db.practice = self.api.conf["open_practice_portal_schedule"] = "A"
                self.row.update(registry_patient="a", stage="available",
                                events='[{"stage":"scheduled"},{"stage":"available"}]')
                with site.connection() as db, patch.object(owner.desk, "_one", return_value=self.row), \
                        patch.object(self.schedule, "_booking", return_value={
                            "registry_patient": "a", "registry_provider": "person", "registry_practice": "practice",
                        }):
                    # Installed reads yield mutable rows. Keep the transactional SQL real.
                    db.row_factory = lambda cur, row: Record(zip((col[0] for col in cur.description), row))
                    self.db.execute.side_effect = db.execute
                    portal = Portal(db, lambda: site.now, None, registry_email=None, schedule=self.schedule)
                    with portal.command():
                        if first == "visits":
                            visit, = portal.visits(epoch)
                            self.assertEqual((visit["state"], visit["eligible"]), ("available", 0))
                        elif first == "staff":
                            self.assertFalse(list(portal.staff_visits(STAFF, "a")))
                        else:
                            self.assertEqual(portal.cancel(epoch, "review", key, 1), ("superseded", key))
                    with portal.command():
                        self.assertEqual(portal.cancel(epoch, "review", key, 1), ("superseded", key))
                        self.assertFalse(list(portal.staff_visits(STAFF, "a")))
                        visit, = portal.visits(epoch)
                        self.assertEqual(visit["version"], 2)
                    events = db.execute("SELECT actor,patient,action FROM audit WHERE outcome='superseded'").fetchall()
                    self.assertEqual(events, [dict(actor="schedule", patient="a", action="cancel")])
                    self.assertFalse(db.execute("SELECT * FROM cancellations").fetchall())


class BookingChoices(TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.site = Site(directory.name)
        self.epoch = self.site.enroll()

    def test_pending_stays_reviewable_at_start(self):
        _, key = self.site.call("book", self.epoch, "one", "first")
        self.site.call("cancel", self.epoch, "cancel", key, 1)
        self.site.now += 2 * 86400
        with self.site.command() as api:
            pending, = api.staff_visits(STAFF, "a")
            self.assertEqual((pending["thread"], pending["state"]), (key, "pending"))
            api.resolve_cancel(STAFF, "a", key, version=1, approve=True)
        self.assertEqual(self.site.call("cancel", self.epoch, "cancel", key, 1), ("cancelled", key))
        self.assertEqual(self.site.count("cancellations"), 1)

    def test_same_time_move_only_excludes_own_occurrence(self):
        _, key = self.site.call("book", self.epoch, "one", "first")
        with self.site.command() as api:
            choices = api.booking_choices(self.epoch, api.visits(self.epoch))
            self.assertNotIn("remote", [s["id"] for s in choices[""]])
            self.assertNotIn("first", [s["id"] for s in choices[key]])
            self.assertIn("remote", [s["id"] for s in choices[key]])
            api.staff_book("lead", "b", "exception", "remote", reason="approved_extra_capacity")
            current = api.booking_choices(self.epoch, api.visits(self.epoch))
            self.assertNotIn("remote", [s["id"] for s in current[key]])
        with self.assertRaises(SlotTaken):
            self.site.call("book", self.epoch, "move", "remote", thread=key, version=1, target_revision=1)

    def test_changed_publication_fails_before_booking_or_move(self):
        self.site.change("UPDATE slots SET location='New address' WHERE id='second'")
        with self.assertRaises(SlotTaken):
            self.site.call("book", self.epoch, "new", "second", target_revision=1)
        _, key = self.site.call("book", self.epoch, "one", "first", target_revision=1)
        move = dict(thread=key, version=1, target_revision=1)
        with self.assertRaises(SlotTaken):
            self.site.call("book", self.epoch, "move", "second", **move)
        self.assertEqual(self.site.call("visits", self.epoch)[1]["id"], "first")
        self.assertEqual(self.site.count("history"), 1)
        updated = dict(move, target_revision=2)
        for _ in range(2):
            self.assertEqual(self.site.call("book", self.epoch, "move", "second", **updated), ("confirmed", key))
        with self.assertRaises(Held):
            self.site.call("book", self.epoch, "move", "second", **move)
        self.site.call("cancel", self.epoch, "cancel", key, 2)
        self.assertEqual(self.site.call("book", self.epoch, "move", "second", **updated), ("changed", key))
        self.assertEqual(self.site.call("book", self.epoch, "one", "first", target_revision=1), ("changed", key))
        self.assertEqual(self.site.count("history"), 2)
        self.assertEqual(self.site.count("cancellations"), 1)
