"""Review a household block on another published day using the installed one-use actions."""

import json
from copy import deepcopy
from datetime import datetime, timezone
from importlib import import_module
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

fixture = import_module(
    ".test_installed_family_moves" if __package__ else "test_installed_family_moves", __package__
)
family = fixture.family
View = fixture.View


class FamilyOptions(TestCase):
    def setUp(self):
        self.actual_capacity = family.sessions.capacity_available
        self.site = fixture.FamilyMoves()
        self.addCleanup(self.site.doCleanups)
        self.site.setUp()
        self.db = self.site.db
        self.first, self.last = self.site.first, self.site.last
        self.primary = self.db.get("policy", "active")["day"]
        grants = self.db.get("grant", "parent")
        for key, row in grants.items():
            row["minutes"] = 20 if key == "Jo" else 30
        self.db.put("grant", "parent", grants)

    def schedule(self, screen, label, selected=()):
        (button,) = [a for section in screen["sections"] for a in section["actions"] if a["label"] == label]
        key = button["key"]
        self.assertRegex(key, "^[a-f0-9]{32}$")
        self.assertEqual(set(button), {"label", "key"})
        refs = [
            c["ref"]
            for section in screen["sections"]
            for c in section["choices"]
            if c["label"].startswith(selected)
        ]
        self.assertEqual(len(refs), len(selected))
        self.site.api.request.headers = {"Idempotency-Key": key}
        view = View()
        command, data = view.consume(key, refs)
        if command == "home":
            return family.home(view)
        return family.schedule(view, command, data)

    def find(self):
        self.site.rows.clear()
        for name in ("Maya", "Jo", "Alex"):
            self.db.put("visits", name, [])
        pick = self.schedule(family.home(View()), "Schedule family")
        return self.schedule(pick, "Find appointments", ("Maya", "Jo"))

    def test_review_other_day_and_confirm_only_the_selected_patients_once(self):
        screen = self.find()
        primary, others = screen["sections"]
        self.assertEqual(primary["heading"], self.primary)
        self.assertEqual(others["heading"], "Other available times")
        labels = [f"Review · {day} · 09:00–09:50" for day in (self.first, self.last)]
        self.assertEqual([action["label"] for action in others["actions"]], labels)
        self.assertNotIn("proof-", json.dumps(screen))
        self.assertNotIn("signature", json.dumps(screen))
        review = self.schedule(screen, labels[1])
        self.assertEqual(review["sections"][0]["heading"], self.last)
        self.assertEqual(review["sections"][0]["lines"][:2], ["09:00 · Maya · 30 min", "09:30 · Jo · 20 min"])
        self.assertNotIn("Alex", json.dumps(review))
        self.site.save.assert_not_called()
        with self.assertRaises(PermissionError):
            self.schedule(screen, "Confirm appointments")
        result = self.schedule(review, "Confirm appointments")
        self.assertEqual(result["message"], "2 appointments confirmed together.")
        self.assertIn("Already saved", self.schedule(review, "Confirm appointments")["message"])
        self.assertEqual(
            [(row.day, row.slot, row.registry_provider) for row in self.site.rows.values()],
            [(self.last, "09:00", "doctor"), (self.last, "09:30", "doctor")],
        )
        self.assertEqual(self.db.get("counter", "calendar"), 1)

    def test_real_capacity_skips_full_primary_and_keeps_reviewed_start_if_an_earlier_slot_opens(self):
        db = self.site.api.db

        def busy(table, filters, fields, **kwargs):
            self.assertTrue(kwargs["for_update"])
            (day,) = filters["day"][1]
            slots = {self.primary: ("09:00", "09:45", "10:30"), self.first: ("09:00",)}
            return [
                SimpleNamespace(
                    name=slot,
                    day=day,
                    slot=slot,
                    stage="scheduled",
                    registry_provider="doctor",
                    registry_patient="other",
                    get=lambda key, default: default,
                )
                for slot in slots.get(day, ())
            ]

        db.get_values.side_effect = busy
        self.site.slots.side_effect = self.actual_capacity
        with patch.object(family.sessions, "frappe", self.site.api):
            review = self.find()
            self.assertEqual(review["sections"][0]["heading"], self.first)
            self.assertEqual(review["sections"][0]["lines"][0], "09:15 · Maya · 30 min")
            self.assertNotIn(self.primary, json.dumps(review))
            self.assertEqual(db.get_values.call_count, 3)
            self.site.clinicians.assert_called_once()
            db.get_values.side_effect = None
            db.get_values.return_value = []
            self.schedule(review, "Confirm appointments")
            self.assertEqual(db.get_values.call_count, 4)
        self.assertEqual(
            [(r.day, r.slot) for r in self.site.rows.values()], [(self.first, "09:15"), (self.first, "09:45")]
        )

    def test_initial_and_selected_offers_recheck_all_activity_dates(self):
        def active(practice, patient, day, **kwargs):
            if patient == "Jo" and day != self.last:
                raise family.patients.PatientNotFound
            return True

        self.site.site.activity.side_effect = active
        review = self.find()
        self.assertEqual(len(review["sections"]), 1)
        self.assertEqual(review["sections"][0]["heading"], self.last)
        self.site.site.activity.side_effect = lambda p, patient, d, **kwargs: patient != "Jo"
        result = self.schedule(review, "Confirm appointments")
        self.assertIn("No appointments were added", result["message"])
        self.site.save.assert_not_called()

    def test_changed_capacity_never_replaces_a_chosen_date_or_start(self):
        label = f"Review · {self.last} · 09:00–09:50"
        original = self.find()
        self.site.slots.side_effect = lambda db, item, **kw: (
            (item["day"], item["slot"]) != (self.last, "09:30")
        )
        self.assertIn("unavailable", self.schedule(original, label)["message"])
        self.site.slots.side_effect = None
        review = self.schedule(self.find(), label)
        self.site.slots.side_effect = lambda db, item, **kw: (
            (item["day"], item["slot"]) != (self.last, "09:30")
        )
        self.assertIn("unavailable", self.schedule(review, "Confirm appointments")["message"])
        self.site.save.assert_not_called()
        self.assertIsNone(self.db.get("counter", "calendar"))

    def test_expiry_through_end_and_current_grants_are_required_on_alternate_day(self):
        grants = self.db.get("grant", "parent")
        grants["Jo"]["expires"] = int(datetime(2030, 1, 14, 9, 49, tzinfo=timezone.utc).timestamp())
        self.db.put("grant", "parent", grants)
        review = self.find()
        self.assertNotIn(self.last, json.dumps(review))
        selected = self.schedule(review, f"Review · {self.first} · 09:00–09:50")
        grants["Jo"]["rights"].remove("schedule")
        self.db.put("grant", "parent", grants)
        with self.assertRaises(PermissionError):
            self.schedule(selected, "Confirm appointments")
        self.site.save.assert_not_called()

    def test_moving_to_alternate_day_keeps_back_out_and_preserves_unselected_siblings(self):
        before = deepcopy(self.site.rows)
        label = f"Review · {self.last} · 09:00–09:50"
        review = self.site.click(self.site.review("Maya", "Jo"), label)
        self.assertIn(self.last + " 09:30", json.dumps(review["sections"][0]))
        self.site.click(review, "Keep appointments")
        self.assertEqual(self.site.rows, before)
        self.site.save.assert_not_called()
        review = self.site.click(self.site.review("Maya", "Jo"), label)
        self.site.click(review, "Confirm move")
        self.assertEqual(self.site.rows["group-Alex"], before["group-Alex"])
        for name, time in (("Maya", "09:00"), ("Jo", "09:30")):
            row = self.site.rows[self.db.get("replacement", "group-" + name)]
            self.assertEqual((row.day, row.slot), (self.last, time))

    def test_unavailable_alternative_does_not_move_the_originals_to_the_default_day(self):
        before = deepcopy(self.site.rows)
        review = self.site.click(self.site.review("Maya", "Jo"), f"Review · {self.last} · 09:00–09:50")
        self.site.slots.side_effect = lambda db, item, **kw: item["day"] != self.last
        self.assertIn("No visits moved", self.site.click(review, "Confirm move")["message"])
        self.assertEqual(self.site.rows, before)
        self.site.save.assert_not_called()

    def test_legacy_site_keeps_the_single_day_review(self):
        policy = self.db.get("policy", "active")
        del policy["move_days"]
        self.db.put("policy", "active", policy)
        review = self.find()
        self.assertEqual(len(review["sections"]), 1)
        self.assertEqual(review["sections"][0]["heading"], self.primary)
        result = self.schedule(review, "Confirm appointments")
        self.assertNotIn("Choose visits to move", json.dumps(result))
        self.assertEqual(self.site.save.call_count, 2)
