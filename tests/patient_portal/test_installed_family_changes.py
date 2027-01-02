"""Selective cancellation through one-use Frappe portal actions, with synthetic Desk rows."""

import json
from contextlib import ExitStack
from copy import deepcopy
from datetime import datetime, timezone
from importlib import import_module
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

fixture = import_module(".test_installed_portal" if __package__ else "test_installed_portal", __package__)
family = fixture.family


class HouseholdChanges(TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.frappe = Mock(PermissionError=PermissionError)
        self.frappe.session = SimpleNamespace(user="parent", sid="browser")
        self.frappe.sessions.get_csrf_token.return_value = "csrf"
        for module in (family, fixture.transport):
            stack.enter_context(patch.object(module, "frappe", self.frappe))
        self.audit = stack.enter_context(patch.object(family, "audit"))
        self.activity = stack.enter_context(
            patch.object(family.lifecycle, "allows_activity", return_value=True)
        )
        stack.enter_context(patch.object(family.sessions, "shared_schedule", return_value=True))
        stack.enter_context(patch.object(family.desk, "enabled", return_value=True))
        self.rows = {}
        self.db = fixture.Memory()
        self.db.log = Mock()
        stack.enter_context(patch.object(fixture.transport, "Store", return_value=self.db))
        until = self.db.now + 7 * 86400
        self.db.put("account", "parent", dict(expires=until, sites={}, forms={}, staff=[]))
        self.db.put(
            "policy", "active", dict(office="office", provider="doctor", clinic="clinic", day="2029-12-31")
        )
        grants = {}
        for label, slot in (("Maya", "09:00"), ("Alex", "09:30"), ("Jo", "10:00")):
            name = "group-" + label
            grants[label] = dict(
                patient=label,
                rights=["view", "visits", "cancel"],
                label=label,
                evidence="proof-" + label,
                expires=until,
            )
            self.db.put("visits", label, [dict(name=name, minutes=30)])
            self.db.put("duration", name, 30)
            self.rows[name] = SimpleNamespace(
                name=name,
                registry_patient=label,
                registry_practice="practice",
                registry_office="office",
                day="2029-12-31",
                slot=slot,
                stage="scheduled",
                events=json.dumps([dict(stage="scheduled")]),
                modified="revision",
                mode="in-person",
                registry_provider="doctor",
                location="clinic",
                visit_type=family.desk.STANDARD_VISIT,
                roster="[]",
            )
        self.db.put("grant", "parent", grants)
        self.frappe.db.get_value.side_effect = self.read
        self.frappe.db.set_value.side_effect = self.write

    def read(self, table, filters, fields, *, for_update, **kwargs):
        self.assertTrue(for_update)
        if table != family.desk.APPOINTMENT:
            return {"Registry Office": "office", "Registry Practice": "UTC", "User": 1}[table]
        row = self.rows.get(filters["name"])
        if row and all(getattr(row, key) == value for key, value in filters.items()):
            return SimpleNamespace(**{key: getattr(row, key) for key in fields})
        return None

    def write(self, table, name, changes):
        self.assertEqual(table, family.desk.APPOINTMENT)
        vars(self.rows[name]).update(changes)

    def act(self, button, refs=None):
        key = button["key"]
        self.frappe.request.headers = {"Idempotency-Key": key}
        view = fixture.transport.View()
        command, data = view.consume(key, refs or [])
        if command == "home":
            return family.home(view)
        return family.changes(view, command, data)

    def review(self, labels):
        calendar = family.home(fixture.transport.View())["sections"][-1]
        chooser = self.act(calendar["actions"][0])["sections"][0]
        self.assertTrue(all(not choice["checked"] for choice in chooser["choices"]))
        refs = [x["ref"] for x in chooser["choices"] if x["label"].split(" · ")[0] in labels]
        return self.act(chooser["actions"][0], refs)

    def test_explicit_confirmation_retires_selected_only_and_replay_is_harmless(self):
        before = deepcopy(self.rows["group-Alex"])
        review = self.review({"Maya", "Jo"})
        self.assertNotIn("Alex", json.dumps(review))
        reads = self.audit.record_portal_response.call_args_list
        self.assertEqual(len(reads), 8)  # Three home, three picker and only two review subjects.
        self.assertEqual([call.kwargs["subjects"] for call in reads[-2:]], [["Maya"], ["Jo"]])
        self.assertNotIn("group-", json.dumps(review))
        self.frappe.db.set_value.assert_not_called()
        confirm = review["sections"][0]["actions"][1]
        for _ in range(2):
            calendar = self.act(confirm)["sections"][-1]
            self.assertEqual(len(calendar["lines"]), 1)
            self.assertIn("Alex", calendar["lines"][0])
        self.assertEqual(before, self.rows["group-Alex"])
        for key in ("group-Maya", "group-Jo"):
            row = self.rows[key]
            self.assertEqual(row.stage, "cancelled")
            events = json.loads(row.events)
            self.assertEqual([e["stage"] for e in events], ["scheduled", "cancelled"])
            self.assertEqual(events[-1]["recorded_by"], "parent")
        self.assertEqual(self.audit.record_event.call_count, 2)
        self.assertEqual(self.db.get("counter", "calendar"), 1)

    def test_keep_and_empty_selection_are_read_only(self):
        self.review(set())
        choice = self.review({"Alex"})["sections"][0]["actions"][0]
        self.assertEqual(self.act(choice)["heading"], "My Accounts")
        self.frappe.db.set_value.assert_not_called()

    def test_visits_and_cancel_rights_are_independent_and_rechecked(self):
        confirm = self.review({"Jo"})["sections"][0]["actions"][1]
        grants = self.db.get("grant", "parent")
        for rights in (["visits", "schedule"], ["cancel"]):
            for row in grants.values():
                row["rights"] = rights
            self.db.put("grant", "parent", grants)
            self.assertNotIn("Choose visits to cancel", json.dumps(family.home(fixture.transport.View())))
            with self.assertRaises(PermissionError):
                self.act(confirm)
        self.frappe.db.set_value.assert_not_called()

    def test_changed_occurrence_blocks_entire_selection(self):
        for field, changed in (
            ("slot", "10:05"),
            ("stage", "started"),
            ("modified", "new"),
            ("registry_office", "other"),
            ("registry_practice", "other"),
            ("registry_provider", "other"),
            ("registry_patient", "other"),
        ):
            with self.subTest(field=field):
                button = self.review({"Maya", "Jo"})["sections"][0]["actions"][1]
                with patch.object(self.rows["group-Jo"], field, changed):
                    self.act(button)
                self.frappe.db.set_value.assert_not_called()

    def test_activity_or_clock_change_invalidates_confirmation(self):
        button = self.review({"Maya"})["sections"][0]["actions"][1]
        self.activity.return_value = False
        self.act(button)
        self.activity.return_value = True
        start = int(datetime(2029, 12, 31, 9, tzinfo=timezone.utc).timestamp())
        self.db.now = start - 60
        button = self.review({"Maya"})["sections"][0]["actions"][1]
        self.db.now = start
        self.act(button)
        self.frappe.db.set_value.assert_not_called()

    def test_authority_must_cover_the_entire_visit(self):
        start = int(datetime(2029, 12, 31, 9, tzinfo=timezone.utc).timestamp())
        grants = self.db.get("grant", "parent")
        grants["Maya"]["expires"] = start + 29 * 60
        self.db.put("grant", "parent", grants)
        calendar = family.home(fixture.transport.View())["sections"][-1]
        self.assertIn("Maya", json.dumps(calendar["lines"]))
        picker = self.act(calendar["actions"][0])
        self.assertNotIn("Maya", json.dumps(picker))
        self.assertIn("Jo", json.dumps(picker))

    def test_ignored_second_update_raises_before_transport_commit(self):
        button = self.review({"Maya", "Jo"})["sections"][0]["actions"][1]

        def ignore_jo(table, name, changes):
            if name != "group-Jo":
                self.write(table, name, changes)

        self.frappe.db.set_value.side_effect = ignore_jo
        with self.assertRaises(PermissionError):
            self.act(button)
        self.assertIsNone(self.db.get("counter", "calendar"))
