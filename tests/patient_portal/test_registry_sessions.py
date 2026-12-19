"""Behavior at the boundary between the portal and the installed schedule."""

from datetime import datetime
from importlib import import_module
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch
from zoneinfo import ZoneInfo

import open_practice
import open_practice.registry as registry
from open_practice.patient_portal.workflows import Held, SlotTaken


with patch.dict(vars(open_practice)), patch.dict(vars(registry)), patch.dict("sys.modules", {"frappe": Mock()}):
    owner = import_module("open_practice.patient_portal.registry_sessions")


class Record(dict):
    __getattr__ = dict.__getitem__


class DeskBooking(TestCase):
    def setUp(self):
        self.api = Mock()
        self.api.conf = {"open_practice_portal_schedule": "practice"}
        self.enterContext(patch.object(owner.sessions, "frappe", self.api))
        self.api.db.get_value.side_effect = lambda table, *a, **k: (
            "America/Denver" if table == "Registry Practice" else "office"
        )
        self.api.db.get_values.return_value = []
        self.enterContext(patch.object(owner, "frappe", self.api))
        self.enterContext(patch.object(owner.desk, "enabled", return_value=True))
        self.activity = self.enterContext(patch.object(owner.lifecycle, "allows_activity", return_value=True))
        self.providers = self.enterContext(patch.object(owner.sessions, "_clinicians",
                                                       return_value=[{"label": "Example Clinician"}]))
        self.locations = self.enterContext(patch.object(owner.sessions, "_location_rows",
                                                       return_value=[Record(location_id="clinic", label="West")]))
        self.db = Mock(practice="practice")
        self.db.appointment.return_value = "original"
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

    def check(self, **changes):
        self.schedule.available(self.patient, {**self.offer, **changes}, "", override=False)

    def test_current_practice_clinician_location_patient_and_wall_time(self):
        self.check()
        self.providers.assert_called_once_with("practice", selected="person")
        self.locations.assert_called_once_with("office")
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
        with patch.object(owner.desk, "save_session_booking", return_value="staff-appointment"), \
                patch.object(self.schedule, "retire") as retire:
            with self.assertRaises(Held):
                self.schedule.save(self.patient, "thread", self.offer, self.visit)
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
        self.db.linked.return_value = False
        self.api.db.get_values.return_value = [self.row]
        self.schedule.reconcile(self.patient, 100)
        self.db.bind.assert_called_once()
        thread, name = self.db.bind.call_args.args
        self.assertEqual(name, "original")
        self.assertTrue(thread and thread != name)
        self.assertEqual(self.db.execute.call_args_list[-2].args[1], (thread, None, "s", 100))
        self.assertEqual(self.db.execute.call_args.args[1], (100, "schedule", "alice", "appointment", "linked"))
        self.db.linked.return_value = True
        self.schedule.reconcile(self.patient, 101)
        self.db.linked.return_value = False
        self.schedule.publications["other"] = self.schedule.publications["s"]
        self.db.execute.return_value = [self.offer, dict(self.offer, id="other")]
        self.schedule.reconcile(self.patient, 102)
        self.db.execute.return_value = [self.offer]
        for field in ("registry_practice", "registry_office", "registry_patient", "registry_provider",
                      "location", "day", "slot", "mode", "visit_type", "stage", "roster"):
            self.api.db.get_values.return_value = [Record(self.row, **{field: "different"})]
            self.schedule.reconcile(self.patient, 103)
        self.db.bind.assert_called_once()
