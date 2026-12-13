"""Synthetic delivery decisions across a same-person split. No messages are sent."""

from contextlib import ExitStack
from importlib import import_module
import sqlite3
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

import open_practice
import open_practice.registry as registry
from open_practice.registry import privacy
from open_practice.registry.tokens import RegistryTokens
from open_practice.registry.transport import ApiFault


DAY = "2026-01-02"
HOME = {"use": "home", "lines": ["10 Synthetic Home Street"], "city": "Denver", "region": "CO",
        "country": "US", "preferred": True, "postal_code": "80202"}
OTHER_ALT = {**HOME, "use": "mailing", "lines": ["Synthetic PO Box 100"]}
PHONE = {"use": "mobile", "number": "555-010-0100", "preferred": True}
PATIENT = {"practice_id": "clinic", "office_id": "office", "patient_id": "patient-x",
           "party_id": "x", "active": True}


class Row(dict):
    __getattr__ = dict.__getitem__


class ContactHoldTests(TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        frappe = Mock()
        stack.enter_context(patch.dict(vars(open_practice)))
        stack.enter_context(patch.dict(vars(registry)))
        stack.enter_context(patch.dict("sys.modules", {"frappe": frappe, "frappe.utils": Mock()}))
        self.split = import_module("open_practice.registry.split_reviews")
        self.guarantors = import_module("open_practice.registry.guarantors")
        protective = import_module("open_practice.registry.protective_effects")
        for module in (self.split, protective):
            stack.enter_context(patch.object(module, "frappe", frappe))
        self.actor = SimpleNamespace(roster_id="registrar", practice_id="clinic")
        self.tokens = RegistryTokens(bytes(range(32)))
        self.holds = {}
        self.instructions = {}
        self.assignments = []

        # Run the actual graph queries against synthetic edges and pair states.
        self.graph = sqlite3.connect(":memory:")
        self.addCleanup(self.graph.close)
        self.graph.executescript("""
            CREATE TABLE `tabRegistry Same Person Edge` (practice, party_a, party_b, ended_at);
            CREATE TABLE `tabRegistry Pair Protection` (practice, party_a, party_b, state);
            INSERT INTO `tabRegistry Same Person Edge` VALUES ('clinic', 'a', 'x', NULL);
        """)
        frappe.db.sql.side_effect = lambda sql, args: self.graph.execute(
            sql.replace("%s", "?").replace("FOR UPDATE", ""), args,
        ).fetchall()
        frappe.db.get_value.side_effect = self._read
        frappe.db.set_value.side_effect = self._update
        frappe.get_doc.side_effect = self._document
        frappe.get_all.side_effect = self._affected
        stack.enter_context(patch.object(self.split, "calendar_date", return_value=DAY))
        stack.enter_context(patch.object(self.split.audit, "record_event"))
        stack.enter_context(patch.object(self.split.audit, "record_held_work"))
        stack.enter_context(patch.object(self.split.audit, "_append_event"))
        stack.enter_context(patch.object(self.guarantors, "timeline", return_value=self.assignments))
        stack.enter_context(patch.object(self.guarantors.patients, "roles_for_parties", return_value=["patient-x"]))
        stack.enter_context(patch.object(privacy.contacts, "project", return_value={
            "phones": [{"version_id": "phone-x", "values": PHONE}],
            "postal_addresses": [{"version_id": "home-x", "values": HOME}],
        }))
        stack.enter_context(patch.object(privacy, "_versions", side_effect=lambda _, p: self.instructions.get(p, [])))
        self._restrict("a", OTHER_ALT)

    def _document(self, fields):
        self.assertEqual(fields["doctype"], privacy.HOLD)

        def insert(*, set_name, ignore_permissions):
            self.assertNotIn(set_name, self.holds)
            self.holds[set_name] = dict(fields, name=set_name, reviewed_channel=None, review_digest=None)

        return SimpleNamespace(insert=insert)

    def _read(self, table, filters, fields, **kwargs):
        if table == "Registry Practice":
            return "UTC"
        self.assertEqual(table, privacy.HOLD)
        row = self.holds.get(filters["name"])
        if row and all(row[k] == v for k, v in filters.items()):
            return Row({k: row[k] for k in fields})

    def _update(self, table, name, values):
        self.assertEqual(table, privacy.HOLD)
        self.holds[name].update(values)

    def _affected(self, table, filters, **kwargs):
        if table == "Registry Patient Role Hold":
            return []
        self.assertEqual(table, privacy.HOLD)
        return [SimpleNamespace(**row) for _, row in sorted(self.holds.items())
                if row["practice"] == filters["practice"] and row["recipient_party"] in filters["recipient_party"][1]]

    def _restrict(self, party, alternate=None, *, code="no_home_mail"):
        values = privacy.parse_instruction({
            "restrictions": [code], "source_ref": "direction-" + party,
            "alternate_channels": {"postal_address": alternate} if alternate else {},
        })
        self.instructions[party] = [{"fact_id": "rule-" + party, "version_id": "version-" + party,
                                     "effective_on": DAY, "effective_through": None, "sequence": 1,
                                     "active": True, "values": values}]

    def _letter(self, ref, role="patient"):
        return privacy.resolve(PATIENT, self.actor, role=role, channel="postal_mail", contact_ref=ref,
                               day=DAY, request_id="lookup", tokens=self.tokens)

    def _review(self, work_id, actor=None):
        return privacy.review_hold(PATIENT, actor or self.actor, work_id=work_id, channel="postal_mail",
                                   day=DAY, request_id="review", tokens=self.tokens)

    def _end_link(self):
        self.graph.execute("UPDATE `tabRegistry Same Person Edge` SET ended_at = ?", (DAY,))
        self.graph.execute("INSERT INTO `tabRegistry Pair Protection` VALUES ('clinic', 'a', 'x', 'open')")

    def _flags(self):
        active = SimpleNamespace(ehr_state="active", ehr_target="ehr-x")
        return self.split.effects._snapshot_flags("clinic", {"patient-x": "x"}, {"patient-x": active}, DAY)

    def _check_disposition(self, decision, contacts):
        affected = self.split._affected_registry_work("clinic", {"a", "x"})
        affected["charge_work"] = []
        dispositions = {
            "contact_work": contacts, "role_work": [], "contact_policy": "keep_for_recheck",
            "role_policy": "recheck_registration", "charge_policy": "retain",
            "restriction_policy": "apply_remaining" if decision == "release" else "retain",
        }
        self.split._disposition({"decision": decision, "dispositions": dispositions}, affected)

    def test_no_voicemail_holds_the_reminder_even_when_a_live_call_is_allowed(self):
        self._restrict("x", code="no_voicemail")
        args = dict(role="patient", day=DAY, request_id="lookup", tokens=self.tokens)
        held = privacy.resolve(PATIENT, self.actor, channel="voicemail", contact_ref="reminder", **args)
        self.assertEqual(held, {"status": "held", "work_id": held["work_id"]})
        self.assertEqual(privacy.resolve(PATIENT, self.actor, channel="voicemail", contact_ref="reminder", **args), held)
        call = privacy.resolve(PATIENT, self.actor, channel="voice_call", contact_ref="call", **args)
        self.assertEqual(call, {"status": "permitted", "channel": "voice_call", "destination": PHONE})

    def test_reviewed_reminder_reopens_when_the_alternate_is_withdrawn_or_replaced(self):
        confirmed = {**OTHER_ALT, "lines": ["Synthetic PO Box 200"]}
        replacement = {**OTHER_ALT, "lines": ["Synthetic PO Box 300"]}
        # The linked record restricts home mail. Only X can designate the alternate.
        self.assertEqual(privacy.export_restriction_codes("clinic", "x", "patient", DAY), ["no_home_mail"])
        for ref, new_address in (("withdrawn", None), ("changed", replacement)):
            with self.subTest(change=ref):
                self._restrict("x", confirmed, code="no_voicemail")
                args = dict(role="patient", channel="voicemail", contact_ref=ref, day=DAY,
                            request_id="reminder", tokens=self.tokens)
                held = privacy.resolve(PATIENT, self.actor, **args)
                work = held["work_id"]
                self.assertEqual(held, {"status": "held", "work_id": work})
                self.assertEqual(self._review(work)["channel"], "postal_mail")
                self.assertEqual(privacy.resolve(PATIENT, self.actor, **args),
                                 {"status": "permitted", "channel": "postal_mail", "destination": confirmed})

                # A different permitted address is still outside the original review.
                reviewed = self.holds[work].copy()
                self._restrict("x", new_address, code="no_voicemail")
                with self.assertRaises(ApiFault) as stale:
                    self._review(work)
                self.assertEqual((stale.exception.status, stale.exception.code), (409, "action_held"))
                self.assertEqual(self.holds[work], reviewed)

                self.assertEqual(privacy.resolve(PATIENT, self.actor, **args), held)
                self.assertEqual(self.holds[work]["state"], "Open")
                self.assertIsNone(self.holds[work]["reviewed_channel"])
                self.assertIsNone(self.holds[work]["review_digest"])
                self.assertEqual(privacy.resolve(PATIENT, self.actor, **args), held)
                if new_address:
                    self.assertEqual(self._letter("fresh")["destination"], replacement)
                    self._review(work)
                    self.assertEqual(privacy.resolve(PATIENT, self.actor, **args),
                                     {"status": "permitted", "channel": "postal_mail", "destination": replacement})
                else:
                    with self.assertRaises(ApiFault) as refused:
                        self._review(work)
                    self.assertEqual(refused.exception.code, "action_held")

    def test_patient_and_self_guarantor_use_only_their_own_confirmed_alternate(self):
        confirmed = {**OTHER_ALT, "lines": ["Synthetic PO Box 200"]}
        self._restrict("x", confirmed)
        for role in ("patient", "guarantor"):
            self.assertEqual(self._letter("statement-" + role, role),
                             {"status": "permitted", "channel": "postal_mail", "destination": confirmed})

    def test_mistaken_link_release_does_not_release_a_held_letter(self):
        # PR-15-L336 and L340. Neither the other person's alternate nor X's home is safe yet.
        held = self._letter("old")
        work = held["work_id"]
        self.assertEqual(held, {"status": "held", "work_id": work})
        self.assertEqual(self.holds[work]["owner_roster"], self.actor.roster_id)
        self.assertEqual(self.holds[work]["recipient_party"], "x")
        self.assertEqual(self._letter("old"), held)
        self._end_link()
        self.assertEqual(self._flags(), {"patient-x": ["no_home_mail"]})
        self.assertEqual(self._letter("old"), held)
        with self.assertRaises(ApiFault) as blocked:
            self._review(work)
        self.assertEqual(blocked.exception.code, "action_held")
        with self.assertRaises(ApiFault) as missing:
            self._check_disposition("release", [])
        self.assertEqual(missing.exception.code, "incomplete_disposition")
        self._check_disposition("release", [work])
        self.graph.execute("UPDATE `tabRegistry Pair Protection` SET state='released'")
        self.assertEqual(self._flags(), {"patient-x": []})
        allowed = {"status": "permitted", "channel": "postal_mail", "destination": HOME}
        self.assertEqual(self._letter("fresh"), allowed)
        self.assertEqual(self._letter("old"), held)
        with self.assertRaises(ApiFault) as denied:
            self._review(work, SimpleNamespace(roster_id="other"))
        self.assertEqual(denied.exception.code, "not_found")
        self.assertEqual(self._review(work), {"status": "reviewed", "work_id": work, "channel": "postal_mail"})
        self.assertEqual(self._letter("old"), allowed)
        self._restrict("x")
        self.assertEqual(self._letter("old"), held)
        self.assertEqual(self.holds[work]["state"], "Open")

    def test_error_ending_a_correct_link_protects_old_and_new_letters(self):
        # PR-15-L348. The active EHR projection carries only the restriction code.
        flags = {"patient-x": ["no_home_mail"]}
        original = self._letter("old")
        self.assertEqual(self._flags(), flags)
        self._end_link()
        self.assertEqual(self._flags(), flags)
        self.assertEqual(self._letter("old"), original)
        second = self._letter("new")
        work = [original["work_id"], second["work_id"]]
        self.assertNotEqual(work[0], work[1])
        self.assertEqual(second, {"status": "held", "work_id": work[1]})
        with self.assertRaises(ApiFault) as missing:
            self._check_disposition("retain", work[:1])
        self.assertEqual(missing.exception.code, "incomplete_disposition")
        self._check_disposition("retain", work)
        self.graph.execute("UPDATE `tabRegistry Pair Protection` SET state='retained'")
        self.assertEqual(self._flags(), flags)
        self.assertEqual(self._letter("old"), original)
        self.assertEqual(self._letter("new"), second)
        # A confirmed local instruction is recorded separately, without copying A's address.
        self._restrict("x")
        self.assertEqual(self._flags(), flags)
        self.assertEqual(self.split._affected_registry_work("clinic", {"x"})["restriction_codes"],
                         {"x": ["no_home_mail"]})
        for name in work:
            with self.assertRaises(ApiFault) as refused:
                self._review(name)
            self.assertEqual(refused.exception.code, "action_held")
        self.assertEqual(self._letter("third")["status"], "held")
        self.assertEqual(len(self.holds), 3)

    def test_unchanged_self_relationship_allows_review_after_confirming_an_alternate(self):
        held = self._letter("unchanged", "guarantor")
        self.holds[held["work_id"]]["relationship_ref"] = ""  # Empty optional field on readback.
        confirmed = {**OTHER_ALT, "lines": ["Synthetic PO Box 200"]}
        self._restrict("x", confirmed)
        self.assertEqual(self._letter("unchanged", "guarantor"), held)
        self.assertEqual(self._review(held["work_id"])["status"], "reviewed")
        self.assertEqual(self._letter("unchanged", "guarantor")["destination"], confirmed)

    def test_implicit_self_hold_cannot_be_reassigned_to_a_new_self_version(self):
        held = self._letter("statement", "guarantor")
        self._end_link()
        self.graph.execute("UPDATE `tabRegistry Pair Protection` SET state='released'")
        self.assignments.append({"party_id": "x", "relationship": "self", "version_id": "new-self",
                                 "effective_on": DAY, "effective_through": None})
        self.assertEqual(self._letter("fresh", "guarantor")["destination"], HOME)
        with self.assertRaises(ApiFault) as refused:
            self._review(held["work_id"])
        self.assertEqual(refused.exception.code, "action_held")
        self.assertEqual(self._letter("statement", "guarantor"), held)
        self.assertIsNone(self.holds[held["work_id"]]["relationship_ref"])
