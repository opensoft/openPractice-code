"""Practice-only rounds approval on the installed portal's shared Desk schedule."""

from contextlib import ExitStack
from copy import deepcopy
from datetime import datetime, timezone
from importlib import import_module
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

import open_practice
import open_practice.patient_portal as portal
import open_practice.registry as registry

if __package__:
    from .test_installed_portal import Memory, stub
else:
    from test_installed_portal import Memory, stub

with (
    patch.dict(vars(open_practice)),
    patch.dict(vars(registry)),
    patch.dict(vars(portal)),
    patch.dict("sys.modules", {"frappe": stub, "frappe.utils": Mock()}),
):
    booking = import_module("open_practice.patient_portal.installed.booking")


class RoundBookings(TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.db = Memory()
        self.api = Mock(PermissionError=PermissionError, DoesNotExistError=LookupError)
        self.api.db.sql.return_value = []
        stack.enter_context(
            patch.dict("sys.modules", {"open_practice.patient_portal.installed.store": booking.store})
        )
        self.api.local.site = "registry.localhost"
        self.api.conf = {
            "open_practice_portal_schedule": "practice",
            "open_practice_flutter_portal": "practice",
            "open_practice_practicelab": 1,
            "registry_bench_acceptance": 1,
        }
        for module in (booking, booking.rounds, booking.sessions, booking.desk, booking.store):
            stack.enter_context(patch.object(module, "frappe", self.api))

        self.window = dict(
            start=780,
            minutes=120,
            outbound=15,
            inbound=15,
            setup=5,
            day=4,
            mode="on-demand",
            confirmed=False,
            provider="clinician",
        )
        self.members = {
            ref: dict(
                patient="patient-" + ref,
                label="Resident " + ref,
                start=self.db.now - 1,
                minutes=minutes,
                until=self.db.now + 86400 * 28,
            )
            for ref, minutes in (("A", 20), ("B", 15))
        }
        self.site = dict(location="site", label="Willow Court", capacity=[self.window], roster=self.members)
        self.view = SimpleNamespace(
            db=self.db,
            user="operator",
            zone="UTC",
            policy=dict(week="2029-12-31", sites={"W": self.site}, office="west"),
            account=dict(expires=self.db.now + 86400 * 28, sites={"W": self.db.now + 86400 * 28}),
            selections=list(self.members),
            staff=Mock(),
            button=lambda label, name, data=None: dict(label=label, command=name, data=data),
            render=lambda heading, sections: sections,
        )
        self.days = [day.isoformat() for day in booking.rounds.dates(self.view.policy, "W")]
        booking.rounds.add_requests(self.view, "W", self.members, "standing")
        self.agreement = SimpleNamespace(
            alf_label="Willow Court", alf_contract_status="contracted", alf_revision=3
        )

        def read(table, filters, *fields, **kwargs):
            if table == "Registry Practice":
                return "UTC"
            self.assertEqual(table, booking.sessions.SESSION_LOCATION)
            self.assertEqual(filters, dict(office="west", name="site", alf_key=["is", "set"]))
            self.assertTrue(kwargs["for_update"])
            return self.agreement

        self.api.db.get_value.side_effect = read
        self.api.db.get_values.return_value = []
        self.sites = stack.enter_context(
            patch.object(
                booking.sessions,
                "_location_rows",
                return_value=[
                    SimpleNamespace(location_id="other", kind="alf"),
                    SimpleNamespace(location_id="site", kind="alf"),
                ],
            )
        )
        self.providers = stack.enter_context(
            patch.object(
                booking.sessions,
                "_clinicians",
                return_value=[dict(provider_id="clinician", label="Dr Example")],
            )
        )
        self.activity = stack.enter_context(
            patch.object(booking.lifecycle, "allows_activity", return_value=True)
        )
        self.reserve = stack.enter_context(patch.object(booking.store, "reserve_shift", create=True))
        self.save = stack.enter_context(
            patch.object(booking.desk, "save_session_booking", side_effect=lambda key, row: key)
        )
        self.event = stack.enter_context(patch.object(booking.audit, "record_event"))
        self.render_plan = booking.rounds.plan
        self.plan = stack.enter_context(patch.object(booking.rounds, "plan"))

    def cover(self, *days):
        for day in days:
            self.db.put("coverage", ["W", day], dict(window=self.window, actor="planner"))

    def offers(self):
        actions = []
        booking.offer(self.view, "W", booking.rounds.current(self.view, "W"), actions)
        return actions

    def review(self):
        (offer,) = self.offers()
        self.assertEqual(offer["label"], "Review visits · Willow Court")
        (page,) = booking.handle(self.view, offer["command"], offer["data"])
        self.assertEqual(page["actions"][0]["command"], "plan")
        self.assertEqual(page["actions"][1]["command"], "book_confirm")
        self.save.assert_not_called()
        self.reserve.assert_not_called()
        return page, page["actions"][1]["data"]

    def refused(self, data):
        before = deepcopy(self.db.rows)
        with self.assertRaises(PermissionError):
            booking.handle(self.view, "book_confirm", data)
        self.assertEqual(before, self.db.rows)
        self.save.assert_not_called()
        self.event.assert_not_called()
        self.reserve.assert_not_called()

    def test_approved_shifts_create_exact_desk_occurrences_and_leave_the_third_pending(self):
        self.assertEqual(self.offers(), [])
        self.cover(*self.days[:2])
        original = self.db.get("needs", "W")
        page, data = self.review()
        self.assertIn("4 to book · 2 still pending", page["lines"])
        self.assertIn(f"{self.days[0]} · 13:20 · Resident A · 20 min", page["lines"])
        self.assertIn(f"{self.days[0]} · 13:40 · Resident B · 15 min", page["lines"])
        booking.handle(self.view, "book_confirm", data)
        self.assertEqual(self.db.get("needs", "W"), original)
        saved = self.db.get("bookings", "W")
        self.assertEqual(len(saved), 4)
        self.assertEqual(self.db.get("counter", "calendar"), 2)
        self.assertEqual([c.args[2] for c in self.reserve.call_args_list], self.days[:2])
        self.assertEqual(self.save.call_count, 4)
        self.assertEqual(self.event.call_count, 4)
        for key, item in saved.items():
            self.assertRegex(item["name"], "^group-[0-9a-f]{32}$")
            self.assertEqual(self.db.get("duration", item["name"]), original[key]["minutes"])
            self.assertEqual(item["patient"], "patient-" + item["resident"])
            expected = dict(
                registry_practice="practice",
                registry_office="west",
                registry_provider="clinician",
                registry_patient=item["patient"],
                day=item["day"],
                slot=item["slot"],
                roster="[]",
                location="site",
                mode="in-person",
                visit_type=booking.desk.STANDARD_VISIT,
            )
            self.save.assert_any_call(item["name"], expected)
        self.assertTrue(all(c.args[0] == self.view.staff.return_value for c in self.event.call_args_list))
        with self.assertRaises(PermissionError):
            booking.handle(self.view, "book_confirm", data)
        self.assertEqual(self.save.call_count, 4)

    def test_clinician_contract_membership_and_known_slot_rechecked_before_writing(self):
        self.cover(*self.days[:2])
        _, data = self.review()
        for field, value in (
            ("alf_revision", 4),
            ("alf_contract_status", "no_contract"),
            ("alf_label", "Other"),
        ):
            with self.subTest(field=field), patch.object(self.agreement, field, value):
                self.refused(data)
        with patch.object(self.sites, "return_value", [SimpleNamespace(location_id="other", kind="alf")]):
            self.refused(data)
        with patch.object(self.providers, "return_value", []):
            self.refused(data)
        with patch.dict(self.members["B"], start=self.db.now):
            self.refused(data)
        with patch.dict(self.members["A"], patient="different-patient"):
            self.refused(data)
        with patch.dict(self.api.conf, registry_bench_acceptance=0):
            self.assertEqual(self.offers(), [])
            self.refused(data)
        with patch.dict(self.api.conf, open_practice_portal_schedule=None):
            self.refused(data)
        with patch.object(self.view.staff, "side_effect", PermissionError):
            self.refused(data)
        self.db.revise()
        self.refused(data)

    def test_account_and_site_scope_must_last_through_each_visit(self):
        self.cover(self.days[0])
        _, data = self.review()
        cutoff = int(datetime.fromisoformat(self.days[0] + "T13:40").replace(tzinfo=timezone.utc).timestamp())
        for mapping, field in ((self.view.account, "expires"), (self.view.account["sites"], "W")):
            with patch.dict(mapping, {field: cutoff}):
                self.refused(data)
                page, _ = self.review()
                self.assertIn("1 to book · 5 still pending", page["lines"])
                self.assertTrue(any("Resident A" in line for line in page["lines"]))
                mapping[field] = cutoff - 60 * 6
                self.assertEqual(self.offers(), [])
        self.view.account["sites"].clear()
        self.assertEqual(self.offers(), [])
        self.save.assert_not_called()

    def test_ineligible_patient_stays_pending_and_cannot_silently_change_a_reviewed_set(self):
        self.cover(self.days[0])
        _, data = self.review()

        def activity(practice, patient, day, *, office):
            self.assertEqual((practice, office, day), ("practice", "west", self.days[0]))
            if patient == "patient-B":
                raise booking.patients.PatientNotFound
            return True

        self.activity.side_effect = activity
        self.refused(data)
        page, data = self.review()
        self.assertIn("1 to book · 5 still pending", page["lines"])
        booking.handle(self.view, "book_confirm", data)
        self.assertEqual(self.save.call_count, 1)
        self.assertEqual(self.save.call_args.args[1]["registry_patient"], "patient-A")

    def test_patient_overlap_with_a_different_provider_invalidates_review(self):
        self.cover(self.days[0])
        _, data = self.review()

        class Row(dict):
            __getattr__ = dict.__getitem__

        other = Row(
            name="existing",
            day=self.days[0],
            slot="13:45",
            stage="scheduled",
            registry_patient="patient-B",
            registry_provider="other",
        )
        self.api.db.get_values.side_effect = lambda table, filters, *args, **kw: (
            [other] if self.days[0] in filters["day"][1] else []
        )
        self.refused(data)
        self.assertTrue(self.api.db.get_values.call_args.kwargs["for_update"])

    def test_wait_for_one_resident_only_within_the_usable_interval(self):
        self.window["minutes"] = 70
        self.cover(self.days[0])
        needs = self.db.get("needs", "W")
        self.db.put("needs", "W", {k: n for k, n in needs.items() if n["resident"] == "A"})

        class Row(dict):
            __getattr__ = dict.__getitem__

        other = Row(
            name="existing",
            day=self.days[0],
            slot="13:20",
            stage="scheduled",
            registry_patient="patient-A",
            registry_provider="other",
        )
        self.api.db.get_values.side_effect = lambda table, filters, *args, **kw: (
            [other] if self.days[0] in filters["day"][1] else []
        )
        page, data = self.review()
        self.assertIn(f"{self.days[0]} · 13:35 · Resident A · 20 min", page["lines"])
        # One more minute of conflict would intrude on return travel.
        other["slot"] = "13:21"
        self.refused(data)
        self.assertFalse(self.offers())
        other["slot"] = "13:20"
        booking.handle(self.view, "book_confirm", data)
        self.assertEqual(self.save.call_args.args[1]["slot"], "13:35")

    def test_one_shift_read_for_plan_then_fresh_reads_for_review_and_confirm(self):
        self.cover(self.days[0])
        with (
            patch.object(booking.rounds, "site_windows", wraps=booking.rounds.site_windows) as read,
            patch.dict("sys.modules", {booking.__name__: booking}),
        ):
            sections = self.render_plan(self.view)
            self.assertEqual(read.call_count, 1)
            (offer,) = [a for a in sections[0]["actions"] if a["command"] == "book_review"]
            booking.handle(self.view, "book_review", offer["data"])
            self.assertEqual(read.call_count, 2)
            booking.handle(self.view, "book_confirm", offer["data"])
            self.assertEqual(read.call_count, 3)

    def test_prefer_another_resident_to_leaving_a_gap(self):
        self.window["minutes"] = 110
        self.cover(self.days[0])

        class Row(dict):
            __getattr__ = dict.__getitem__

        other = Row(
            name="existing",
            day=self.days[0],
            slot="13:20",
            stage="scheduled",
            registry_patient="patient-A",
            registry_provider="other",
        )
        self.api.db.get_values.side_effect = lambda table, filters, *args, **kw: (
            [other] if self.days[0] in filters["day"][1] else []
        )
        page, data = self.review()
        self.assertIn(f"{self.days[0]} · 13:20 · Resident B · 15 min", page["lines"])
        self.assertIn(f"{self.days[0]} · 13:35 · Resident A · 20 min", page["lines"])
        other["portal_minutes"] = 60
        self.refused(data)
        page, data = self.review()
        self.assertIn("1 to book · 5 still pending", page["lines"])
        booking.handle(self.view, "book_confirm", data)
        self.assertEqual(self.save.call_count, 1)
        self.assertEqual(self.save.call_args.args[1]["registry_patient"], "patient-B")

    def test_undated_demand_uses_next_shift_and_preserves_prior_bookings(self):
        self.db.put("needs", "W", {})
        self.cover(*self.days[:2])
        self.view.selections = ["A"]
        booking.rounds.add_requests(self.view, "W", self.members, "request")
        prior = dict(
            resident="A",
            admission=self.members["A"]["start"],
            patient="patient-A",
            name="first",
            day=self.days[0],
            slot="13:20",
            minutes=20,
            provider="clinician",
            location="site",
        )
        self.db.put("bookings", "W", {"old": prior})
        _, data = self.review()
        booking.handle(self.view, "book_confirm", data)
        self.assertEqual(self.db.get("bookings", "W")["old"], prior)
        self.assertEqual(booking.rounds.current(self.view, "W"), {})
        self.assertEqual(self.save.call_count, 1)
        self.assertEqual(self.save.call_args.args[1]["day"], self.days[1])
        self.reserve.assert_called_once_with(self.view, "W", self.days[1], self.window)

    def test_missing_duration_or_booking_aborts_before_reserving_any_shifts(self):
        self.cover(self.days[0])
        _, data = self.review()
        store = self.db.put
        for missing in ("duration", "bookings"):

            def skip(kind, key, value):
                if kind != missing:
                    store(kind, key, value)

            with self.subTest(missing=missing), patch.object(self.db, "put", side_effect=skip):
                with self.assertRaises(PermissionError):
                    booking.handle(self.view, "book_confirm", data)
                self.reserve.assert_not_called()
                self.api.db.commit.assert_not_called()

    def test_partial_desk_failure_never_commits_or_reserves_a_shift(self):
        self.cover(self.days[0])
        _, data = self.review()
        self.save.side_effect = lambda key, row: key if row["registry_patient"] == "patient-A" else "other"
        with self.assertRaises(PermissionError):
            booking.handle(self.view, "book_confirm", data)
        self.reserve.assert_not_called()
        self.api.db.commit.assert_not_called()
        self.assertIsNone(self.db.get("bookings", "W"))

    def test_fixed_shift_excludes_visits_ending_after_discharge(self):
        self.window.update(mode="fixed", confirmed=True)
        self.members["B"]["until"] = self.db.now + 86400 * 3
        page, data = self.review()
        self.assertIn("3 to book · 3 still pending", page["lines"])
        booking.handle(self.view, "book_confirm", data)
        self.assertEqual(self.reserve.call_count, 3)
