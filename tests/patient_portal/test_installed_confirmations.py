"""Synthetic facility receipts are site-scoped and bound to current Desk occurrences."""

import json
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
    transport = import_module("open_practice.patient_portal.installed.api")
    confirmations = import_module("open_practice.patient_portal.installed.confirmations")
    rounds = confirmations.rounds


class VisitReceipts(TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.frappe = Mock(PermissionError=PermissionError)
        stack.enter_context(patch.object(confirmations, "frappe", self.frappe))
        stack.enter_context(patch.object(rounds, "frappe", self.frappe))
        self.activity = stack.enter_context(
            patch.object(confirmations.lifecycle, "allows_activity", return_value=True)
        )
        self.audit = stack.enter_context(patch.object(rounds, "_audit_roster"))
        self.locations = stack.enter_context(
            patch.object(
                confirmations.sessions,
                "_location_rows",
                return_value=[SimpleNamespace(location_id="private-alf", kind="alf")],
            )
        )
        self.db = Memory()
        self.until = self.db.now + 14 * 86400
        self.members, self.bookings, self.rows = {}, {}, {}
        for i, slot in enumerate(("13:20", "13:35", "13:50"), 1):
            ref = f"A{i}"
            member = dict(
                label="Resident " + ref,
                patient="private-patient-" + ref,
                start=self.db.now - 1,
                until=self.until,
            )
            self.members[ref] = member
            booking = dict(
                name="private-desk-" + ref,
                resident=ref,
                admission=member["start"],
                patient=member["patient"],
                provider="private-provider",
                location="private-alf",
                day="2029-12-31",
                slot=slot,
                minutes=15,
            )
            self.bookings["need-" + ref] = booking
            self.db.put("duration", booking["name"], 15)
            self.rows[booking["name"]] = dict(
                name=booking["name"],
                registry_practice=self.db.practice,
                registry_office="office",
                registry_patient=member["patient"],
                registry_provider=booking["provider"],
                day=booking["day"],
                slot=slot,
                mode="in-person",
                location=booking["location"],
                visit_type=confirmations.desk.STANDARD_VISIT,
                roster="[]",
                stage="scheduled",
                modified="revision",
                events="private-events",
            )
        self.db.put("bookings", "A", self.bookings)
        self.account = dict(sites={"A": self.until}, ack_sites=["A"], expires=self.until)
        self.site = dict(location="private-alf", label="Willow", roster=self.members)
        self.v = SimpleNamespace(
            db=self.db,
            user="private-coordinator",
            account=self.account,
            zone="UTC",
            policy=dict(office="office", sites={"A": self.site}),
            actions={},
            selections=[],
            render=lambda title, sections: sections,
        )
        self.v.button = transport.View.button.__get__(self.v)
        self.v.select = transport.View.select.__get__(self.v)
        self.link = dict(
            name="private-alf", office="office", alf_label="Willow", alf_contract_status="contracted"
        )
        self.frappe.db.get_value.side_effect = self.lookup
        stack.enter_context(patch.object(rounds, "facility", side_effect=lambda v, cmd, site: self.show()))

    def lookup(self, table, filters, fields, *, for_update, **kwargs):
        self.assertTrue(for_update)
        if table == confirmations.sessions.SESSION_LOCATION:
            return "registry-alf" if filters == self.link else None
        self.assertEqual(table, confirmations.desk.APPOINTMENT)
        row = self.rows.get(filters["name"])
        if row and all(row[k] == value for k, value in filters.items()):
            return SimpleNamespace(**{k: row[k] for k in fields})
        return None

    def show(self):
        sections = []
        confirmations.append_visits(self.v, "A", self.members, sections)
        return sections

    def click(self, screen, label, selected=()):
        (action,) = [a for s in screen for a in s["actions"] if a["label"] == label]
        command, data, options = self.v.actions[action["key"]]
        self.v.selections = [
            options[c["ref"]] for s in screen for c in s["choices"] if c["label"].startswith(selected)
        ]
        return confirmations.handle(self.v, command, data)

    def review(self):
        screen = self.show()
        self.assertFalse(any(c["checked"] for c in screen[0]["choices"]))
        self.assertNotIn("private-", json.dumps(screen))
        return self.click(screen, "Review acknowledgment", ("Resident A1", "Resident A3"))

    def test_selected_only_shared_across_shifts_without_disclosing_private_data(self):
        original = deepcopy(self.db.rows)
        review = self.review()
        self.assertEqual(original, self.db.rows)
        self.assertNotIn("Resident A2", json.dumps(review))
        self.audit.assert_called_once_with(self.v, "A", ["A1", "A3"])
        self.assertNotIn("private-", json.dumps(review))
        result = self.click(review, "Confirm acknowledgment")
        receipts = [r for (kind, key), r in self.db.rows.items() if kind == "acknowledgment"]
        self.assertEqual({r["name"] for r in receipts}, {"private-desk-A1", "private-desk-A3"})
        self.assertTrue(all(r["actor"] == self.v.user and r["at"] == self.db.now for r in receipts))
        self.assertEqual(self.db.get("bookings", "A"), self.bookings)
        self.frappe.db.set_value.assert_not_called()
        self.v.user = "next-shift"
        self.assertEqual(result[0]["lines"], self.show()[0]["lines"])
        self.assertEqual(sum(line.endswith("Acknowledged") for line in result[0]["lines"]), 2)
        self.assertEqual(len(result[0]["choices"]), 1)
        self.assertTrue(result[0]["choices"][0]["label"].startswith("Resident A2"))
        self.assertNotIn("private-", json.dumps(self.show()))

    def test_another_shift_acknowledges_one_after_review(self):
        prior = self.review()
        self.v.user = "next-shift"
        review = self.click(self.show(), "Review acknowledgment", ("Resident A3",))
        self.click(review, "Confirm acknowledgment")
        before = deepcopy(self.db.rows)
        self.v.user = "private-coordinator"
        with self.assertRaises(PermissionError):
            self.click(prior, "Confirm acknowledgment")
        self.assertEqual(before, self.db.rows)

    def test_recheck_each_desk_occurrence_scope_and_authority_before_any_writes(self):
        review = self.review()
        before = deepcopy(self.db.rows)
        row = self.rows["private-desk-A3"]
        for target, changes in (
            (self.account, dict(ack_sites=[])),
            (self.account, dict(sites={})),
            (self.site, dict(location="other")),
            (self.link, dict(alf_contract_status="expired")),
            (self.members["A3"], dict(start=self.db.now)),
            (self.members["A3"], dict(patient="different")),
            (row, dict(registry_practice="other")),
            (row, dict(registry_office="other")),
            (row, dict(registry_patient="other")),
            (row, dict(registry_provider="other")),
            (row, dict(location="other")),
            (row, dict(slot="14:00")),
            (row, dict(day="2030-01-01")),
            (row, dict(stage="cancelled")),
            (row, dict(modified="different")),
            (row, dict(events="changed")),
        ):
            with (
                self.subTest(change=changes),
                patch.dict(target, changes),
                self.assertRaises(PermissionError),
            ):
                self.click(review, "Confirm acknowledgment")
        self.assertEqual(before, self.db.rows)

    def test_visit_end_and_start_boundaries(self):
        end = int(datetime(2029, 12, 31, 14, 5, tzinfo=timezone.utc).timestamp())
        for record, key in (
            (self.members["A3"], "until"),
            (self.account, "expires"),
            (self.account["sites"], "A"),
        ):
            with patch.dict(record, {key: end}):
                review = self.review()
                record[key] -= 1
                with self.assertRaises(PermissionError):
                    self.click(review, "Confirm acknowledgment")
        self.db.now = end - 15 * 60
        self.assertFalse(self.show())

    def test_missing_or_inactive_visit_never_surfaces(self):
        self.activity.return_value = False
        self.assertFalse(self.show())
        self.activity.side_effect = confirmations.patients.PatientNotFound()
        self.assertFalse(self.show())
        self.activity.side_effect = None
        self.activity.return_value = True
        self.db.put("duration", "private-desk-A2", 30)
        self.assertNotIn("Resident A2", json.dumps(self.show()))
        self.account["ack_sites"] = []
        (section,) = self.show()
        self.assertFalse(section["actions"] or section["choices"])
        self.assertIn("Resident A1", json.dumps(section["lines"]))
        self.db.put("bookings", "A", {})
        self.assertFalse(self.show())
