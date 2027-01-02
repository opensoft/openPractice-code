"""Local Frappe transport, permissions, calendar and roster regressions."""

from contextlib import ExitStack
from copy import deepcopy
from datetime import date, datetime, timezone
from importlib import import_module
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

import open_practice
import open_practice.patient_portal as portal
import open_practice.registry as registry

stub = Mock(PermissionError=PermissionError, DoesNotExistError=LookupError)
stub.whitelist.return_value = lambda function: function
with (
    patch.dict(vars(open_practice)),
    patch.dict(vars(registry)),
    patch.dict(vars(portal)),
    patch.dict("sys.modules", {"frappe": stub, "frappe.utils": Mock()}),
):
    transport = import_module("open_practice.patient_portal.installed.api")
    family = import_module("open_practice.patient_portal.installed.family")
    rounds = import_module("open_practice.patient_portal.installed.rounds")
    store = import_module("open_practice.patient_portal.installed.store")
    registry_sessions = import_module("open_practice.patient_portal.registry_sessions")


class Memory:
    practice = "practice"
    now = int(datetime(2029, 12, 30, tzinfo=timezone.utc).timestamp())

    def __init__(self):
        self.rows = {}

    def get(self, kind, key, default=None):
        return deepcopy(self.rows.get((kind, store.fingerprint(key)), default))

    def put(self, kind, key, value):
        self.rows[kind, store.fingerprint(key)] = deepcopy(value)

    def revise(self):
        self.put("counter", "calendar", self.get("counter", "calendar", 0) + 1)


class Installed(TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.frappe = Mock(PermissionError=PermissionError, DoesNotExistError=LookupError)
        for module in (transport, family, rounds, store, family.sessions):
            stack.enter_context(patch.object(module, "frappe", self.frappe))
        self.db = Memory()
        self.until = self.db.now + 35 * 86400
        self.member = dict(start=self.db.now - 1, until=self.until, label="A1", minutes=15)
        self.window = dict(
            day=0,
            provider="person",
            start=780,
            minutes=180,
            mode="fixed",
            confirmed=True,
            outbound=15,
            inbound=15,
            setup=5,
        )
        self.site = dict(label="Willow", roster={"resident": self.member}, capacity=[self.window])
        self.v = SimpleNamespace(
            db=self.db,
            user="a",
            zone="UTC",
            selections=["resident"],
            policy=dict(
                week="2029-12-31",
                day="2029-12-31",
                sites={"A": self.site},
                office="office",
                clinic="clinic",
                provider="person",
                start=540,
                end=720,
            ),
            account=dict(expires=self.until, sites={"A": self.until}, forms={}, staff=[]),
            staff=Mock(),
            button=Mock(),
            render=lambda title, sections: sections,
        )
        self.members = self.site["roster"]

    def test_disabled_or_mismatched_practice_is_absent(self):
        self.frappe.local.site = "registry.localhost"
        self.frappe.conf = {
            "registry_bench_acceptance": 1,
            "open_practice_portal_schedule": "practice",
            "open_practice_flutter_portal": "practice",
        }
        self.assertEqual(store.site(), "practice")
        for key in self.frappe.conf:
            with patch.dict(self.frappe.conf, {key: None}), self.assertRaises(LookupError):
                store.site()
        self.frappe.local.site = "elsewhere"
        with self.assertRaises(LookupError):
            store.site()

    def test_inactive_office_cannot_redeem_an_old_screen(self):
        self.db.put("policy", "active", self.v.policy)
        self.db.put("account", "a", self.v.account)
        self.frappe.session = SimpleNamespace(user="a", sid="session")
        self.frappe.db.get_value.return_value = None
        with patch.object(transport, "Store", return_value=self.db), self.assertRaises(PermissionError):
            transport.View()
        self.frappe.db.get_value.assert_called_once_with(
            "Registry Office", dict(name="office", practice="practice", active=1), "name", for_update=True
        )

    def test_new_grant_allows_refresh_but_invalidates_mutations(self):
        view = object.__new__(transport.View)
        view.db, view.session, view.epoch = self.db, "session", "new"
        key = "a" * 32
        self.frappe.request.headers = {"Idempotency-Key": key}
        for name in ("approve", "confirm", "home", "logout"):
            self.db.put(
                "screen", "session", dict(epoch="old", expires=self.until, actions={key: [name, None, {}]})
            )
            if name in ("home", "logout"):
                self.assertEqual(view.consume(key, []), (name, None))
            else:
                with self.assertRaises(PermissionError):
                    view.consume(key, [])
        with self.assertRaises(PermissionError):
            view.consume(key, ["forged"])

    def test_receipt_rejects_a_changed_selection(self):
        view = object.__new__(transport.View)
        view.db, view.session, view.epoch = self.db, "session", "new"
        key = "b" * 32
        self.frappe.request.headers = {"Idempotency-Key": key}
        self.db.put("receipt", ["session", key], dict(epoch="new", intent=store.fingerprint(["one"])))
        self.assertEqual(view.consume(key, ["one"]), ("home", None))
        with self.assertRaises(PermissionError):
            view.consume(key, ["two"])

    def test_calendar_is_audited_for_visible_appointments_only(self):
        self.v.account["sites"] = {}
        record = dict(
            patient="child", rights=["view", "visits"], label="Child", evidence="proof", expires=self.until
        )
        self.db.put("visits", "child", [dict(name="visit", minutes=30)])
        self.frappe.db.get_value.return_value = SimpleNamespace(
            stage="scheduled", day="2029-12-31", slot="09:00"
        )
        with (
            patch.object(family.lifecycle, "allows_activity", return_value=True),
            patch.object(family.audit, "record_portal_response") as audit,
        ):
            for expiry in (self.until, self.db.now):
                self.db.put("grant", "a", {"child": dict(record, expires=expiry)})
                sections = family.home(self.v)
                self.assertEqual(bool(sections), expiry == self.until)
            self.assertEqual(audit.call_count, 1)
            self.assertEqual(audit.call_args.kwargs["action"], "calendar")
            self.assertEqual(audit.call_args.kwargs["subjects"], ["child"])

    def test_entire_visit_must_be_authorized(self):
        end = int(datetime(2029, 12, 31, 9, 30, tzinfo=timezone.utc).timestamp())
        with patch.object(family.sessions, "capacity_available", return_value=True):
            self.assertIsNone(family.block(self.v, [("child", 30, "proof", end - 1)], 540, {}))
            self.assertEqual(len(family.block(self.v, [("child", 30, "proof", end)], 540, {})), 1)

    def test_original_offer_list_reads_lengths_through_the_locked_connection(self):
        class Row(dict):
            __getattr__ = dict.__getitem__

        self.frappe.local.site = "registry.localhost"
        db = self.frappe.db
        row = Row(
            name="group-" + "a" * 32,
            stage="scheduled",
            day="2029-12-31",
            slot="09:00",
            registry_practice="practice",
            registry_patient="child",
            registry_provider="person",
        )
        db.get_values.return_value = [row]
        db.sql.return_value = [(store.fingerprint(row.name), "30")]
        with (
            patch.dict("sys.modules", {store.__name__: store}),
            patch.object(registry_sessions, "frappe", self.frappe),
        ):
            projection = registry_sessions._OfferRead()
            for slot, free in (("09:15", False), ("09:20", False), ("09:30", True)):
                booking = dict(row, slot=slot, registry_patient="someone-else")
                self.assertEqual(family.sessions.capacity_available(projection, booking, zone="UTC"), free)
        db.get_values.assert_called_once()

    def test_full_morning_scanned_once_per_attempt_even_after_portal_is_disabled(self):
        class Row(dict):
            __getattr__ = dict.__getitem__

        api = self.frappe
        api.local.site = "registry.localhost"
        api.conf = {"open_practice_portal_schedule": "practice"}
        rows = [
            Row(
                name=f"group-{i}",
                stage="scheduled",
                registry_provider="person",
                registry_patient="other",
                day="2029-12-31",
                slot=f"{9 + i // 2:02d}:{i % 2 * 30:02d}",
            )
            for i in range(6)
        ]
        api.db.get_values.return_value = rows
        api.db.sql.return_value = [(store.fingerprint(row.name), "30") for row in rows]
        with (
            patch.dict("sys.modules", {store.__name__: store}),
            patch.object(family.desk, "enabled", return_value=True),
            patch.object(family.sessions, "_clinicians", return_value=[{}]),
            patch.object(family.sessions, "_location_rows", return_value=[{}]),
        ):
            for attempt in (1, 2):
                self.assertIsNone(family.candidate(self.v, [("child", 15, "proof", self.until)]))
                self.assertEqual(api.db.get_values.call_count, attempt)
                self.assertEqual(api.db.sql.call_count, attempt)
            api.db.sql.return_value = []
            self.assertIsNone(family.sessions._capacity_rows(api.db, "practice", ["2029-12-31"]))

    def submit(self, kind):
        return rounds.add_requests(self.v, "A", self.members, kind)

    def test_pending_requests_do_not_duplicate_or_mix(self):
        for first, other, count in (("standing", "request", 3), ("request", "standing", 1)):
            self.db.rows.clear()
            self.assertTrue(self.submit(first))
            self.assertTrue(self.submit(first))
            self.assertFalse(self.submit(other))
            self.assertEqual(len(rounds.current(self.db, self.v.policy, "A")), count)
            self.assertEqual(self.db.get("counter", "calendar"), 1)

    def test_end_of_admission_and_coordinator_expiry_bound_the_visible_series(self):
        self.submit("standing")
        self.v.account["sites"]["A"] = self.db.now + 7 * 86400
        self.assertEqual(len(rounds.visible_requests(self.v, "A", self.members)), 1)
        self.v.account["sites"]["A"] = self.until
        self.member["until"] = self.db.now + 14 * 86400
        self.assertEqual(len(rounds.visible_requests(self.v, "A", self.members)), 2)
        with patch.object(rounds, "availability", return_value=True):
            lines = rounds.plan(self.v)[0]["lines"]
        self.assertIn("1 pending", lines)
        self.assertIn("A1 · 2030-01-07 · fixed", lines)
        self.assertNotIn("A1 · 2030-01-14 · fixed", lines)

    def test_an_undated_request_cannot_be_assigned_after_discharge(self):
        self.submit("request")
        self.member["until"] = self.db.now + 86400
        with patch.object(rounds, "availability", return_value=True):
            self.assertIn("1 pending", rounds.plan(self.v)[0]["lines"])

    def test_shift_change_requires_a_fresh_draft_and_current_membership(self):
        self.db.put("draft", "A", dict(revision=2, entries={}))
        data = dict(site="A", revision=1, roster=store.fingerprint(self.members))
        with self.assertRaises(PermissionError):
            rounds.facility(self.v, "request", data)
        self.v.account["sites"]["A"] = self.db.now
        with self.assertRaises(PermissionError):
            rounds.facility(self.v, "request", dict(data, revision=2))
        self.assertFalse(self.db.get("needs", "A"))

    def test_on_demand_confirmation_is_bound_to_demand_and_desk_capacity(self):
        self.window.update(mode="on-demand", confirmed=False)
        self.submit("standing")
        day = date(2029, 12, 31)
        data = dict(site="A", day=day.isoformat(), proposal=rounds.proposal(self.v, "A", day))
        self.db.revise()
        with patch.object(rounds, "availability", return_value=True), self.assertRaises(PermissionError):
            rounds.confirm(self.v, data)
        data["proposal"] = rounds.proposal(self.v, "A", day)
        with patch.object(rounds, "availability", return_value=False), self.assertRaises(PermissionError):
            rounds.confirm(self.v, data)
        self.assertFalse(self.db.get("coverage", ["A", day.isoformat()]))
        with patch.object(rounds, "availability", return_value=True):
            result = rounds.confirm(self.v, data)
        self.assertIn("2 pending", result[0]["lines"])
        self.assertIn(
            "2029-12-31 · 180 min shift · 30 driving · 5 setup · 145 patient minutes", result[0]["lines"]
        )
