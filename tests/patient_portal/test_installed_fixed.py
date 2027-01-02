"""Only a designated facility coordinator can book one published fixed shift."""

import json
from contextlib import ExitStack
from copy import deepcopy
from importlib import import_module
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

import open_practice
import open_practice.patient_portal as portal
from open_practice import registry

if __package__:
    from .test_installed_portal import Memory
else:
    from test_installed_portal import Memory


class FixedShift(TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        api = Mock(PermissionError=PermissionError, DoesNotExistError=LookupError)
        api.whitelist.return_value = lambda f: f
        api.local.site = "registry.localhost"
        api.conf = {
            "open_practice_flutter_portal": "practice",
            "open_practice_portal_schedule": "practice",
            "open_practice_practicelab": 1,
            "registry_bench_acceptance": 1,
        }
        for package in (open_practice, portal, registry):
            stack.enter_context(patch.dict(vars(package)))
        stack.enter_context(patch.dict("sys.modules", {"frappe": api, "frappe.utils": Mock()}))
        self.fixed = import_module("open_practice.patient_portal.installed.fixed")
        self.dispatch = import_module("open_practice.patient_portal.installed.workflows").dispatch
        view = import_module("open_practice.patient_portal.installed.api").View
        booking = self.fixed.booking
        self.db = Memory()
        self.day, self.later = "2029-12-31", "2030-01-07"
        until = self.db.now + 28 * 86400
        self.window = {
            "day": 0,
            "provider": "private-doctor",
            "mode": "fixed",
            "confirmed": True,
            "start": 780,
            "minutes": 70,
            "outbound": 15,
            "inbound": 15,
            "setup": 5,
        }
        self.members = {
            ref: {
                "patient": "private-" + ref,
                "label": "Resident " + ref,
                "minutes": 15,
                "start": self.db.now - 1,
                "until": until,
            }
            for ref in "ABCDE"
        }
        self.site = {
            "label": "Willow Court",
            "location": "private-alf",
            "roster": self.members,
            "capacity": [self.window],
            "published_days": [self.day],
        }
        self.v = SimpleNamespace(
            db=self.db,
            user="private-shift",
            zone="UTC",
            actions={},
            selections=[],
            policy={"office": "west", "sites": {"A": self.site}, "week": self.day},
            account={"expires": until, "sites": {"A": until}, "book_sites": ["A"], "staff": []},
            staff=Mock(side_effect=AssertionError("No staff privileges")),
            render=lambda title, sections: {"heading": title, "sections": sections},
        )
        self.v.button = view.button.__get__(self.v)
        self.v.select = view.select.__get__(self.v)
        self.rows = {}
        self.contract = SimpleNamespace(
            alf_label="Willow Court", alf_contract_status="contracted", alf_revision=1
        )
        api.db.get_value.side_effect = self.read
        api.db.get_values.return_value = []
        api.db.sql.side_effect = self.shifts
        stack.enter_context(
            patch.object(
                booking.sessions,
                "_location_rows",
                return_value=[SimpleNamespace(location_id="private-alf", kind="alf")],
            )
        )
        stack.enter_context(
            patch.object(
                booking.sessions,
                "_clinicians",
                return_value=[{"provider_id": "private-doctor", "label": "private-name"}],
            )
        )
        self.activity = stack.enter_context(
            patch.object(booking.lifecycle, "allows_activity", return_value=True)
        )
        self.save = stack.enter_context(
            patch.object(booking.desk, "save_session_booking", side_effect=self.insert)
        )
        self.audit = stack.enter_context(patch.object(booking.audit, "record_event"))
        self.reads = stack.enter_context(patch.object(booking.audit, "record_portal_response"))
        self.needs = {
            "private-" + ref: {
                "resident": ref,
                "admission": self.members[ref]["start"],
                "minutes": 15,
                "day": day,
                "submitted": self.db.now,
                "by": "private-other",
            }
            for ref, day in zip("ABCDE", [self.day, None, None, self.later, self.day])
        }
        self.members["E"]["until"] = self.db.now + 3600  # Hidden request, discharge before the shift.
        self.db.put("needs", "A", self.needs)

    def read(self, table, filters, fields, **kwargs):
        booking = self.fixed.booking
        if table == "Registry Practice":
            return "UTC"
        if table == booking.sessions.SESSION_LOCATION:
            return "private-link" if fields == "alf_key" else self.contract
        self.assertEqual(table, booking.desk.APPOINTMENT)
        row = self.rows[filters["name"]]
        self.assertLessEqual(filters.items(), row.items())
        return SimpleNamespace(**row)

    def shifts(self, query, params):
        self.assertIn("round_shifts", query)
        return [
            (ref, json.dumps(data))
            for (kind, ref), data in self.db.rows.items()
            if kind == "round_shifts" and ref in params[1]
        ]

    def insert(self, key, item):
        self.rows[key] = {**item, "name": key, "modified": "now", "stage": "scheduled", "events": "[]"}
        return key

    def choices(self):
        sections = []
        self.fixed.append_options(self.v, "A", self.members, sections)
        return [a for s in sections for a in s["actions"]]

    def click(self, button):
        command, data, mapping = self.v.actions[button["key"]]
        self.assertFalse(mapping)
        return self.dispatch(self.v, command, data)

    def review(self):
        (option,) = self.choices()
        self.assertEqual(option["label"], "Review fixed shift · " + self.day)
        screen = self.click(option)
        self.assertEqual(screen["heading"], "Review fixed shift")
        self.assertNotIn("private-", json.dumps(screen))
        (section,) = screen["sections"]
        back, confirm = section["actions"]
        self.assertEqual(back["label"], "Back to roster")
        self.assertEqual(confirm["label"], "Confirm fixed shift · " + self.day)
        self.save.assert_not_called()
        return section["lines"], confirm

    def test_only_visible_occurrences_on_published_day_and_whole_shift_reserved(self):
        lines, button = self.review()
        self.assertIn("13:20 · Resident A · 15 min", lines)
        self.assertIn("13:35 · Resident B · 15 min", lines)
        self.assertIn("2 to book · 2 still pending", lines)
        self.assertIn("full 70-minute shift", lines[-1])
        self.assertEqual(self.reads.call_args.kwargs["subjects"], ["A", "A", "B"])
        result = self.click(button)
        self.assertEqual(self.v.message, "Booked 2 visits for Willow Court.")
        self.assertEqual(result["heading"], "Willow Court")
        self.assertNotIn("private-", json.dumps(result))
        sections = {s["heading"]: s for s in result["sections"]}
        self.assertEqual(len(sections["Awaiting review"]["lines"]), 2)
        self.assertIn("Resident A · 2029-12-31 13:20 · 15 min", sections["Upcoming visits"]["lines"])
        self.assertNotIn("Published rounds", sections)
        self.assertEqual(self.db.get("needs", "A"), self.needs)
        self.assertEqual(set(self.db.get("bookings", "A")), {"private-A", "private-B"})
        self.assertEqual(
            self.db.get("round_shifts", ["private-doctor", self.day]),
            [{"site": "A", "start": 780, "end": 850}],
        )
        self.assertEqual(self.audit.call_count, 2)
        for event in self.audit.call_args_list:
            actor = event.args[0]
            self.assertEqual(actor.role, "portal_facility")
            self.assertEqual(actor.roster_id, self.fixed.fingerprint([self.v.user, "A"]))
        self.v.staff.assert_not_called()
        with self.assertRaises(PermissionError):
            self.click(button)
        self.assertEqual(self.save.call_count, 2)

    def test_each_published_date_has_its_own_proposal(self):
        self.site["published_days"] = [self.day, self.day, self.later, "2030-02-04"]
        options = self.choices()
        self.assertEqual(
            [a["label"] for a in options], ["Review fixed shift · " + day for day in (self.day, self.later)]
        )
        review = self.click(options[1])
        self.click(review["sections"][0]["actions"][1])
        self.assertEqual({row["day"] for row in self.rows.values()}, {self.later})
        self.assertIn("private-D", self.db.get("bookings", "A"))
        self.assertNotIn("private-A", self.db.get("bookings", "A"))

    def test_recheck_scope_and_publication_before_saving(self):
        _, button = self.review()
        before = deepcopy(self.db.rows)
        _, end = self.fixed.rounds.interval(self.v, "A", self.fixed.rounds.dates(self.v.policy, "A")[0])
        for target, changes in (
            (self.v.account, {"book_sites": []}),
            (self.v.account, {"book_sites": "A"}),
            (self.v.account, {"sites": {}}),
            (self.v.account, {"expires": end - 1}),
            (self.v.account["sites"], {"A": end - 1}),
            (self.site, {"published_days": [self.later]}),
            (self.site, {"additional_providers": ["private-second"]}),
            (self.window, {"mode": "on-demand"}),
            (self.window, {"mode": "flexible"}),
            (self.window, {"confirmed": False}),
        ):
            with (
                self.subTest(changes=changes),
                patch.dict(target, changes),
                self.assertRaises(PermissionError),
            ):
                self.click(button)
        self.v.account.pop("book_sites")
        self.assertFalse(self.choices())
        self.assertEqual(self.db.rows, before)
        self.save.assert_not_called()

    def test_change_in_contract_coverage_or_eligibility_invalidates_review(self):
        _, button = self.review()
        with (
            patch.object(self.contract, "alf_contract_status", "expired"),
            self.assertRaises(PermissionError),
        ):
            self.click(button)
        self.db.put("coverage", ["A", self.day], {"window": self.window, "at": self.db.now})
        with self.assertRaises(PermissionError):
            self.click(button)
        self.db.put("coverage", ["A", self.day], None)
        self.activity.side_effect = lambda practice, patient, *args, **kwargs: patient != "private-A"
        with self.assertRaises(PermissionError):
            self.click(button)
        self.activity.side_effect = None
        self.needs.pop("private-B")
        self.db.put("needs", "A", self.needs)
        with self.assertRaises(PermissionError):
            self.click(button)
        self.save.assert_not_called()

    def test_shift_that_has_started_is_unavailable_even_before_first_visit(self):
        _, button = self.review()
        self.db.now += 37 * 3600
        self.assertFalse(self.choices())
        with self.assertRaises(PermissionError):
            self.click(button)
        self.save.assert_not_called()
