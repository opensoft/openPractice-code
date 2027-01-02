"""Installed appointment moves use the existing household fixtures and live one-use command handling."""

import json
from copy import deepcopy
from datetime import datetime, timezone
from importlib import import_module
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

fixture = import_module(
    ".test_installed_family_changes" if __package__ else "test_installed_family_changes", __package__
)
family = fixture.family
View = fixture.fixture.transport.View


class FamilyMoves(TestCase):
    def setUp(self):
        self.site = fixture.HouseholdChanges()
        self.addCleanup(self.site.doCleanups)
        self.site.setUp()
        self.db, self.rows = self.site.db, self.site.rows
        self.api = self.site.frappe
        policy = self.db.get("policy", "active")
        self.first, self.last = "2030-01-07", "2030-01-14"
        policy.update(move_days=[self.first, self.last], start=540, end=660)
        self.db.put("policy", "active", policy)
        until = self.db.now + 28 * 86400
        self.db.put("account", "parent", dict(self.db.get("account", "parent"), expires=until))
        grants = self.db.get("grant", "parent")
        for row in grants.values():
            row["rights"] += ["move", "schedule"]
            row["expires"] = until
        self.db.put("grant", "parent", grants)
        self.db.put("duration", "group-Jo", 20)
        self.db.put("visits", "Jo", [dict(name="group-Jo", minutes=20)])
        self.api.db.get_value.side_effect = self.read
        self.slots = self.mock(family.sessions, "capacity_available", return_value=True)
        self.clinicians = self.mock(family.sessions, "_clinicians", return_value=[{"provider_id": "doctor"}])
        self.clinics = self.mock(family.sessions, "_location_rows", return_value=[{"location_id": "clinic"}])
        self.save = self.mock(family.desk, "save_session_booking", side_effect=self.insert)

    def mock(self, module, name, **kwargs):
        mock = patch.object(module, name, **kwargs)
        self.addCleanup(mock.stop)
        return mock.start()

    def read(self, table, filters, fields, **options):
        if table == family.desk.APPOINTMENT and fields == "stage":
            return getattr(self.site.read(table, filters, ("stage",), **options), "stage", None)
        return self.site.read(table, filters, fields, **options)

    def insert(self, name, item):
        self.rows[name] = SimpleNamespace(
            name=name, stage="scheduled", modified="new", events=json.dumps([dict(stage="scheduled")]), **item
        )
        return name

    def click(self, screen, label, labels=()):
        (key,) = [a["key"] for s in screen["sections"] for a in s["actions"] if a["label"] == label]
        refs = [c["ref"] for s in screen["sections"] for c in s["choices"] if c["label"].startswith(labels)]
        self.assertEqual(len(refs), len(labels))
        self.api.request.headers = {"Idempotency-Key": key}
        view = View()
        command, data = view.consume(key, refs)
        if command == "home":
            return family.home(view)
        if command.startswith("cancel_"):
            return family.changes(view, command, data)
        return family.move(view, command, data)

    def review(self, *labels):
        pick = self.click(family.home(View()), "Choose visits to move")
        self.assertTrue(all(not choice["checked"] for choice in pick["sections"][0]["choices"]))
        return self.click(pick, "Review new times", labels)

    def test_move_subset_consecutive_history_audit_replay_and_cancel_replacement(self):
        sibling = deepcopy(self.rows["group-Alex"])
        review = self.review("Maya", "Jo")
        self.assertFalse(any("Alex" in line for s in review["sections"] for line in s["lines"]))
        self.assertNotIn("group-", json.dumps(review))
        self.assertIn("2030-01-07 09:30", json.dumps(review))
        self.save.assert_not_called()
        result = self.click(review, "Confirm move")
        self.assertEqual(result["message"], "Moved 2 appointments.")
        result = self.click(review, "Confirm move")
        self.assertIn("Already saved", result["message"])
        self.assertEqual(self.save.call_count, 2)
        self.assertEqual(self.db.get("counter", "calendar"), 1)
        self.assertEqual(self.rows["group-Alex"], sibling)
        for label, time, length in (("Maya", "09:00", 30), ("Jo", "09:30", 20)):
            original = "group-" + label
            self.assertEqual(self.rows[original].stage, "cancelled")
            self.assertEqual(json.loads(self.rows[original].events)[-1]["reason"], "moved")
            replacement = self.db.get("replacement", original)
            row = self.rows[replacement]
            self.assertEqual((row.day, row.slot, row.registry_provider), (self.first, time, "doctor"))
            self.assertEqual(self.db.get("duration", replacement), length)
            self.assertTrue(
                any(
                    call.kwargs["action"] == "move_session"
                    and call.kwargs["subjects"] == [label, original, replacement]
                    for call in self.site.audit.record_event.call_args_list
                )
            )
        pick = self.click(result, "Choose visits to cancel")
        cancellation = self.click(pick, "Review cancellation", ("Jo",))
        self.click(cancellation, "Confirm cancellation")
        self.assertEqual(self.rows[replacement].stage, "cancelled")
        self.assertEqual(self.rows[self.db.get("replacement", "group-Maya")].stage, "scheduled")

    def test_keep_or_lose_reviewed_times_preserves_all_originals(self):
        original = deepcopy(self.rows)
        self.click(self.review("Maya"), "Keep appointments")
        review = self.review("Maya", "Jo")
        self.slots.side_effect = lambda db, item, **kw: item["day"] != self.first
        result = self.click(review, "Confirm move")
        self.assertIn("No visits moved", result["message"])
        self.assertEqual(self.rows, original)
        self.save.assert_not_called()
        later = self.review("Jo")
        self.assertIn(self.last, json.dumps(later))
        self.click(later, "Confirm move")
        self.assertEqual(self.rows[self.db.get("replacement", "group-Jo")].day, self.last)

    def test_old_and_new_day_activity_and_staffing_rechecked(self):
        for day in ("2029-12-31", self.first):
            review = self.review("Maya", "Jo")
            self.site.activity.side_effect = lambda practice, patient, d, **kw: patient != "Jo" or d != day
            self.click(review, "Confirm move")
            self.site.activity.side_effect = None
        for lookup in (self.clinics, self.clinicians):
            review = self.review("Maya", "Jo")
            lookup.side_effect = lambda *a, **kw: []
            self.click(review, "Confirm move")
            lookup.side_effect = None
        review = self.review("Maya", "Jo")
        self.rows["group-Jo"].slot = "10:30"
        self.click(review, "Confirm move")
        self.save.assert_not_called()
        self.api.db.set_value.assert_not_called()

    def test_move_requires_explicit_rights_and_expiry_through_new_end(self):
        grants = self.db.get("grant", "parent")
        for right in ("move", "schedule", "visits"):
            review = self.review("Maya", "Jo")
            reduced = deepcopy(grants)
            reduced["Jo"]["rights"].remove(right)
            self.db.put("grant", "parent", reduced)
            with self.assertRaises(PermissionError):
                self.click(review, "Confirm move")
            pick = self.click(family.home(View()), "Choose visits to move")
            self.assertFalse(
                any(c["label"].startswith("Jo ") for s in pick["sections"] for c in s["choices"])
            )
            self.db.put("grant", "parent", grants)
        grants["Jo"]["expires"] = int(datetime(2030, 1, 7, 9, 49, tzinfo=timezone.utc).timestamp())
        self.db.put("grant", "parent", grants)
        self.assertIn("No later", self.review("Maya", "Jo")["message"])
        self.save.assert_not_called()

    def test_unavailable_patient_is_hidden_without_blocking_other_family_members(self):
        review = self.review("Maya", "Jo")

        def activity(practice, patient, day, **kwargs):
            if patient == "Jo":
                raise family.patients.PatientNotFound
            return True

        self.site.activity.side_effect = activity
        after = self.click(review, "Confirm move")
        lines = [line for section in after["sections"] for line in section["lines"]]
        self.assertFalse(any(line.startswith("Jo") for line in lines))
        self.assertTrue(any(line.startswith("Maya") for line in lines))
        self.assertEqual(self.review("Maya")["heading"], "Review replacement appointments")
        self.save.assert_not_called()
        self.api.db.set_value.assert_not_called()

    def test_role_unavailable_on_replacement_days_keeps_both_originals(self):
        review = self.review("Maya", "Jo")

        def activity(practice, patient, day, **kwargs):
            if patient == "Jo" and day in (self.first, self.last):
                raise family.patients.PatientNotFound
            return True

        self.site.activity.side_effect = activity
        after = self.click(review, "Confirm move")
        self.assertIn("No later", after["message"])
        self.save.assert_not_called()
        self.api.db.set_value.assert_not_called()

    def test_two_distinct_visits_for_one_patient_move_together_without_overlap(self):
        second = deepcopy(self.rows["group-Jo"])
        second.name, second.slot = "group-later", "10:30"
        self.rows[second.name] = second
        self.db.put("duration", second.name, 30)
        visits = self.db.get("visits", "Jo") + [dict(name=second.name, minutes=30)]
        self.db.put("visits", "Jo", visits)
        review = self.review("Jo", "Jo")
        result = self.click(review, "Confirm move")
        self.assertEqual(result["message"], "Moved 2 appointments.")
        moved = [self.rows[self.db.get("replacement", visit["name"])] for visit in visits]
        self.assertEqual(
            [(r.registry_patient, r.day, r.slot) for r in moved],
            [("Jo", self.first, "09:00"), ("Jo", self.first, "09:20")],
        )
        self.assertTrue(all(self.rows[visit["name"]].stage == "cancelled" for visit in visits))
        self.assertEqual(self.rows["group-Maya"].stage, "scheduled")
        self.assertEqual(len(self.db.get("visits", "Jo")), 4)

    def test_missing_second_replacement_raises_without_retiring_originals(self):
        review = self.review("Maya", "Jo")

        def skip_second(name, item):
            if item["registry_patient"] == "Maya":
                self.insert(name, item)
            return name

        self.save.side_effect = skip_second
        with self.assertRaises(PermissionError):
            self.click(review, "Confirm move")
        self.api.db.set_value.assert_not_called()
        self.assertIsNone(self.db.get("counter", "calendar"))
