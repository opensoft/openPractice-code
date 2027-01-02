"""Parallel fixed rounds for the installed practice's explicitly assigned clinicians."""

import json
from collections import Counter
from copy import deepcopy
from datetime import date
from importlib import import_module
from unittest import TestCase
from unittest.mock import patch

fixture = import_module(
    ".test_installed_round_bookings" if __package__ else "test_installed_round_bookings", __package__
)
booking = fixture.booking
reserve_shift = booking.store.reserve_shift


class TeamRounds(TestCase):
    def setUp(self):
        self.case = fixture.RoundBookings()
        self.addCleanup(self.case.doCleanups)
        self.case.setUp()
        modules = patch.dict("sys.modules", {booking.__name__: booking})
        modules.start()
        self.addCleanup(modules.stop)
        self.v = self.case.view
        self.db = self.v.db
        self.window = self.case.window
        self.window.update(mode="fixed", confirmed=True, minutes=65, day=1)
        self.site = self.case.site
        self.site.update(
            label="Cedar Grove",
            additional_providers=["second"],
            roster={
                f"D{i}": {
                    **self.case.members["B"],
                    "label": f"Resident D{i}",
                    "patient": f"patient-D{i}",
                }
                for i in range(1, 6)
            },
        )
        self.case.agreement.alf_label = self.site["label"]
        self.v.policy["sites"] = {"D": self.site}
        self.v.account["sites"] = {"D": self.v.account["expires"]}
        self.v.selections = list(self.site["roster"])
        self.days = [day.isoformat() for day in booking.rounds.dates(self.v.policy, "D")]
        self.day = self.days[0]
        self.labels = {"clinician": "Dr West", "second": "Dr East"}
        self.case.providers.side_effect = self.clinicians
        self.case.reserve.side_effect = reserve_shift
        self.parties = {"clinician": "party-a", "second": "party-b"}
        self.case.api.db.sql.side_effect = self.blocks
        self.assertTrue(booking.rounds.add_requests(self.v, "D", self.site["roster"], "standing"))
        self.all_requests = self.db.get("needs", "D")
        self.select_requests({self.day: 5})

    def clinicians(self, practice, *, selected):
        self.assertEqual(practice, self.db.practice)
        if selected not in self.labels:
            return []
        return [{"provider_id": selected, "label": self.labels[selected]}]

    def blocks(self, query, args):
        if "Registry Roster Binding" in query:
            self.assertEqual(args, (self.db.practice,))
            self.assertIn("FOR UPDATE", query)
            return list(self.parties.items())
        self.assertIn("kind='round_shifts'", query)
        self.assertIn("FOR UPDATE", query)
        self.assertEqual(args[0], self.db.practice)
        return [
            (ref, json.dumps(value))
            for (kind, ref), value in self.db.rows.items()
            if kind == "round_shifts" and ref in args[1]
        ]

    def select_requests(self, counts):
        needs = {
            key: value
            for key, value in self.all_requests.items()
            if int(value["resident"][1:]) <= counts.get(value["day"], 0)
        }
        self.db.put("needs", "D", needs)

    def review(self):
        sections = self.case.render_plan(self.v)
        (action,) = [a for a in sections[0]["actions"] if a["command"] == "book_review"]
        self.assertEqual(action["label"], "Review visits · Cedar Grove")
        (review,) = booking.handle(self.v, "book_review", action["data"])
        self.assertEqual(review["actions"][1]["command"], "book_confirm")
        self.assertNotIn("patient-D", json.dumps(review))
        self.assertNotIn("second", json.dumps(review))
        for line in review["lines"]:
            self.assertIn(line, sections[0]["lines"])
        return review["lines"], review["actions"][1]["data"]

    def test_two_clinicians_book_four_exact_visits_and_leave_the_fifth_pending(self):
        lines, data = self.review()
        self.assertIn(f"{self.day} · 2 eligible · 2 used", lines)
        self.assertIn("4 to book · 1 still pending", lines)
        for slot in ("13:20", "13:35"):
            for label in self.labels.values():
                self.assertTrue(any(slot in line and line.endswith(label) for line in lines))
        self.case.save.assert_not_called()
        self.case.reserve.assert_not_called()
        booking.handle(self.v, "book_confirm", data)
        booked = self.db.get("bookings", "D")
        self.assertEqual(len(booked), 4)
        self.assertEqual(len({item["patient"] for item in booked.values()}), 4)
        self.assertEqual(
            {(item["provider"], item["slot"]) for item in booked.values()},
            {(provider, slot) for provider in self.labels for slot in ("13:20", "13:35")},
        )
        self.assertEqual(len(booking.rounds.current(self.v, "D")), 1)
        self.assertEqual(self.case.save.call_count, 4)
        self.assertEqual(self.case.event.call_count, 4)
        self.assertEqual(self.case.reserve.call_count, 2)
        for provider in self.labels:
            self.assertEqual(
                self.db.get("round_shifts", [provider, self.day]),
                [{"site": "D", "start": 780, "end": 845}],
            )
        for item in booked.values():
            self.case.save.assert_any_call(item["name"], booking._appointment(self.v, item))
        with self.assertRaises(PermissionError):
            booking.handle(self.v, "book_confirm", data)
        self.assertEqual(self.case.save.call_count, 4)

    def test_providers_sharing_one_registry_party_cannot_supply_two_teams(self):
        _, data = self.review()
        self.parties["second"] = self.parties["clinician"]
        self.case.refused(data)
        plan = self.case.render_plan(self.v)[0]
        self.assertFalse(plan["actions"])
        self.assertFalse(any("to book" in line for line in plan["lines"]))

    def test_lapsed_agreement_displays_no_proposed_assignments(self):
        self.case.agreement.alf_contract_status = "expired"
        plan = self.case.render_plan(self.v)[0]
        self.assertFalse(plan["actions"])
        self.assertTrue(any(line.startswith("5 pending.") for line in plan["lines"]))
        self.assertFalse(any("Resident D" in line for line in plan["lines"]))

    def test_shared_day_projections_are_reloaded_each_step(self):
        self.case.api.db.get_values.reset_mock()
        _, data = self.review()
        # Plan and review each read three days once across both clinicians.
        self.assertEqual(self.case.api.db.get_values.call_count, 6)
        booking.handle(self.v, "book_confirm", data)
        self.assertEqual(self.case.api.db.get_values.call_count, 9)

    def test_use_only_needed_clinicians_per_date(self):
        self.select_requests({self.day: 2, self.days[1]: 3})
        lines, data = self.review()
        self.assertIn(f"{self.day} · 2 eligible · 1 used", lines)
        self.assertIn(f"{self.days[1]} · 2 eligible · 2 used", lines)
        booking.handle(self.v, "book_confirm", data)
        self.assertEqual(
            Counter(call.args[2] for call in self.case.reserve.call_args_list),
            {self.day: 1, self.days[1]: 2},
        )
        self.assertIsNone(self.db.get("round_shifts", ["second", self.day]))
        self.assertEqual(self.case.save.call_count, 5)

    def test_unavailable_primary_leaves_an_eligible_alternate_for_one_visit(self):
        self.select_requests({self.day: 1})
        del self.labels["clinician"]
        lines, data = self.review()
        self.assertIn(f"{self.day} · 1 eligible · 1 used", lines)
        self.assertIn("Dr East", lines[2])
        booking.handle(self.v, "book_confirm", data)
        self.case.reserve.assert_called_once_with(
            self.v, "D", self.day, {**self.window, "provider": "second"}
        )
        self.assertEqual(self.case.save.call_args.args[1]["registry_provider"], "second")

    def test_stale_contract_clinician_or_staff_grant_stops_entire_confirmation(self):
        _, data = self.review()
        with patch.dict(self.labels, second="Renamed"):
            self.case.refused(data)
        with patch.dict(self.labels, {"clinician": "Dr West"}, clear=True):
            self.case.refused(data)
        with patch.object(self.case.agreement, "alf_revision", 5):
            self.case.refused(data)
        with patch.dict(self.v.account["sites"], D=self.db.now):
            self.case.refused(data)
        with patch.object(self.v.staff, "side_effect", PermissionError):
            self.case.refused(data)
        with patch.dict(self.window, confirmed=False):
            self.case.refused(data)

    def test_each_drive_and_setup_checked_again_before_any_write(self):
        _, data = self.review()

        class Row(dict):
            __getattr__ = dict.__getitem__

        row = Row(
            name="other",
            registry_provider="second",
            registry_patient="other-patient",
            stage="scheduled",
            day=self.day,
        )
        self.case.api.db.get_values.side_effect = lambda table, filters, *args, **kwargs: (
            [row] if self.day in filters["day"][1] else []
        )
        for slot in ("12:55", "13:15", "14:00"):
            with self.subTest(slot=slot):
                row["slot"] = slot
                self.case.refused(data)
                lines, _ = self.review()
                self.assertIn(f"{self.day} · 1 eligible · 1 used", lines)
                self.assertIn("2 to book · 3 still pending", lines)

    def test_no_extra_capacity_for_duplicate_providers_or_duplicate_patients(self):
        self.site["additional_providers"] = ["clinician", "second", "second"]
        self.labels["second"] = self.labels["clinician"]
        members = self.site["roster"]
        for ref in ("D2", "D3"):
            members[ref]["patient"] = members["D1"]["patient"]
        lines, data = self.review()
        self.assertIn(f"{self.day} · 2 eligible · 2 used", lines)
        self.assertTrue(any("Clinician 1" in line for line in lines))
        self.assertTrue(any("Clinician 2" in line for line in lines))
        self.assertIn("3 to book · 2 still pending", lines)
        booking.handle(self.v, "book_confirm", data)
        self.assertEqual(len({c.args[1]["registry_patient"] for c in self.case.save.call_args_list}), 3)

    def test_already_reserved_provider_is_not_reused_for_later_requests(self):
        self.select_requests({self.day: 1})
        _, data = self.review()
        booking.handle(self.v, "book_confirm", data)
        prior = deepcopy(self.db.get("bookings", "D"))
        self.select_requests({self.day: 3})
        lines, data = self.review()
        self.assertIn(f"{self.day} · 1 eligible · 1 used", lines)
        booking.handle(self.v, "book_confirm", data)
        current = self.db.get("bookings", "D")
        for key, record in prior.items():
            self.assertEqual(current[key], record)
        self.assertEqual(len(current), 3)
        self.assertFalse(booking.team_windows(self.v, "D", date.fromisoformat(self.day), self.window))
