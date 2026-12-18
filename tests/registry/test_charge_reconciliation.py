"""PR-15 registry charge decisions with synthetic graph, ledger and audit inputs."""

from contextlib import ExitStack
from importlib import import_module
import sqlite3
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

import open_practice
import open_practice.registry as registry
from open_practice.registry.dependencies import ChargeHistory
from open_practice.registry.tokens import RegistryTokens
from open_practice.registry.transport import ApiFault


DAY = "2026-03-17"
DUE = "2026-06-01"
CLEAR = {"status": "normal_finalization", "work_ids": []}


class ChargeReconciliationTest(TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        site = Mock()
        stack.enter_context(patch.dict(vars(open_practice)))
        stack.enter_context(patch.dict(vars(registry)))
        stack.enter_context(patch.dict("sys.modules", {"frappe": site, "frappe.utils": Mock()}))
        self.charges = import_module("open_practice.registry.charge_reconciliation")
        lifecycle = import_module("open_practice.registry.lifecycle")
        stack.enter_context(patch.object(self.charges, "frappe", site))
        stack.enter_context(patch.object(lifecycle, "allows_activity", return_value=True))

        # Execute the actual link, split and outstanding-work SQL on local rows.
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.db.executescript("""
            CREATE TABLE `tabRegistry Same Person Edge` (practice, party_a, party_b, ended_at);
            CREATE TABLE `tabRegistry Pair Protection` (practice, party_a, party_b, charge_state);
            CREATE TABLE `tabRegistry Charge Reconciliation`
                (name PRIMARY KEY, practice, kind, patient_a, patient_b, service_on, audit_event,
                 state, fact_ref, filing_on, escalated_on, owner_roster);
            INSERT INTO `tabRegistry Same Person Edge` VALUES ('clinic','a','b',NULL);
        """)
        site.db.sql.side_effect = self._sql
        site.db.get_value.side_effect = self._work
        site.db.set_value.side_effect = self._update
        site.db.get_values.side_effect = self._due
        site.db.exists.return_value = True
        site.get_doc.side_effect = self._document
        self.audit = stack.enter_context(patch.object(self.charges, "audit"))
        self.events = {}
        self.audit.record_event.side_effect = self._record
        self.audit.read_event_after.side_effect = self._read
        self.actor = SimpleNamespace(practice_id="clinic", roster_id="assignee")
        self.tokens = RegistryTokens(bytes(range(32)))
        self.pair = SimpleNamespace(name="pair", party_a="a", party_b="b")
        self.patients = {p: dict(patient_id=p, party_id=p[-1], active=True) for p in ("role-a", "role-b")}
        self.history = {"role-a": (), "role-b": (ChargeHistory(DAY, "original", "prior-charge", DUE),)}
        stack.enter_context(patch.object(self.charges, "charge_history", side_effect=lambda _, p, now: self.history[p]))
        stack.enter_context(patch.object(self.charges.patients, "get_patient", side_effect=lambda _, p: self.patients[p]))
        stack.enter_context(patch.object(self.charges.patients, "roles_for_parties",
                                         side_effect=lambda _, parties: ["role-" + p for p in sorted(parties)]))

    def _sql(self, sql, args, as_dict=False):
        rows = self.db.execute(sql.replace("%s", "?").replace("FOR UPDATE", ""), args)
        if not as_dict:
            return rows.fetchall()
        names = [col[0] for col in rows.description]
        return [SimpleNamespace(**dict(zip(names, row))) for row in rows]

    def _work(self, table, name, *args, **kwargs):
        self.assertEqual(table, self.charges.WORK)
        result = self._sql("SELECT * FROM `tabRegistry Charge Reconciliation` WHERE name=?", (name,), True)
        return result[0] if result else None

    def _document(self, row):
        self.assertEqual(row["doctype"], self.charges.WORK)

        def insert(*, set_name, ignore_permissions):
            self.db.execute("""INSERT INTO `tabRegistry Charge Reconciliation` VALUES
                (:name,:practice,:kind,:patient_a,:patient_b,:service_on,:audit_event,
                 :state,:fact_ref,:filing_on,NULL,:owner_roster)""", dict(row, name=set_name))

        return SimpleNamespace(insert=insert)

    def _update(self, table, name, field, value):
        self.assertEqual(table, self.charges.WORK)
        commands = {
            "state": "UPDATE `tabRegistry Charge Reconciliation` SET state=? WHERE name=?",
            "escalated_on": "UPDATE `tabRegistry Charge Reconciliation` SET escalated_on=? WHERE name=?",
            "filing_on": "UPDATE `tabRegistry Charge Reconciliation` SET filing_on=? WHERE name=?",
        }
        self.db.execute(commands[field], (value, name))

    def _due(self, table, filters, fields, **kwargs):
        self.assertEqual(table, self.charges.WORK)
        return self.db.execute("""SELECT name FROM `tabRegistry Charge Reconciliation`
            WHERE practice=? AND state=? AND filing_on<=? AND escalated_on IS NULL ORDER BY name""",
            (filters["practice"], filters["state"], filters["filing_on"][1])).fetchall()

    def _record(self, actor, **event):
        key = str(len(self.events))
        self.events[key] = event
        return key

    def _read(self, practice, event, *, action, subjects):
        self.assertEqual(practice, "clinic")
        self.assertEqual(self.events[event]["action"], action)
        self.assertEqual(self.events[event]["subjects"], subjects)
        return self.events[event]["after"]

    def _end(self):
        self.db.execute("UPDATE `tabRegistry Same Person Edge` SET ended_at=?", (DAY,))
        self.db.execute("INSERT INTO `tabRegistry Pair Protection` VALUES ('clinic','a','b','held')")

    def _fact(self, ref, **changes):
        fact = dict(patient_id="role-a", service_on=DAY, encounter_ref="republished", fact_ref=ref, event="new")
        return self.charges.assess_fact(self.actor, {**fact, **changes}, tokens=self.tokens, request_id="test")

    def _held(self, result):
        self.assertEqual(result["status"], "held")
        work, = result["work_ids"]
        row = self._work(self.charges.WORK, work)
        self.assertEqual((row.state, row.owner_roster), ("held", "assignee"))
        return row

    def _prepare(self, encounter, *, actor=None, day=DAY):
        self.audit._master_key.return_value = bytes(range(32))
        return self.charges.billing_held("clinic", "role-a", day, encounter,
                                         actor=actor or self.actor, request_id="prepare")

    def _reviews(self):
        rows = self.db.execute("""SELECT audit_event, kind, owner_roster, filing_on, escalated_on
            FROM `tabRegistry Charge Reconciliation` ORDER BY name""").fetchall()
        result = []
        for event, *values in rows:
            data = self.events[event]["after"]
            result.append((data["fact_ref"] or data["encounter_ref"], *values))
        return sorted(result, key=lambda row: row[0] or "")

    def test_preparation_queues_each_republished_encounter_on_one_day(self):
        self.assertTrue(self._prepare("new-1"))
        other = SimpleNamespace(practice_id="clinic", roster_id="other")
        self.assertTrue(self._prepare("new-2", actor=other))
        self.assertEqual(len(self.charges.escalate_due(self.actor, DUE, request_id="due")), 2)
        before = self.db.total_changes
        self.assertTrue(self._prepare("new-1", actor=other))
        self.assertTrue(self._prepare("new-2"))
        self.assertEqual(self.db.total_changes, before)
        self.assertEqual(self._reviews(), [("new-1", "same_date", "assignee", DUE, DUE),
                                           ("new-2", "same_date", "other", DUE, DUE)])
        self.assertFalse(self._prepare("unrelated", day="2026-03-18"))

    def test_preparation_distinguishes_fact_ids_from_encounters(self):
        self._held(self._fact("clinical-fact", encounter_ref="encounter-1"))
        self.assertTrue(self._prepare("encounter-1"))
        self.assertTrue(self._prepare("encounter-2"))
        self.assertEqual([row[0] for row in self._reviews()], ["clinical-fact", "encounter-2"])

    def test_existing_day_hold_survives_missing_history_and_read_only_checks(self):
        self._held(self._fact("first"))
        before = self.db.total_changes
        with patch.object(self.charges, "_conflicts", side_effect=AssertionError("unexpected history read")):
            self.assertTrue(self.charges.billing_held("clinic", "role-a", DAY, "next", preview=True))
            self.assertTrue(self.charges.billing_held("clinic", "role-a", DAY, "next"))
        self.audit.read_event_after.reset_mock()
        for history in ((), None):
            self.history["role-b"] = history
            self.assertTrue(self._prepare("next"))
        self.audit.read_event_after.assert_not_called()
        self.assertEqual(self.db.total_changes, before)

    def test_preparation_checks_authority_even_with_a_previous_hold(self):
        self._held(self._fact("first"))
        other = SimpleNamespace(practice_id="other", roster_id="other")
        with self.assertRaisesRegex(ApiFault, "permission_denied"):
            self._prepare("next", actor=other)
        self.assertEqual(len(self._reviews()), 1)

    def test_preparation_keeps_void_rebill_specific_across_dates(self):
        self.patients["role-b"].update(active=False, deactivation_reason="duplicate")
        self._held(self._fact("correction", encounter_ref="original", event="corrected"))
        self.history["role-b"] = (ChargeHistory(DAY, "original", "original-charge", "2026-05-01"),)
        self.assertTrue(self._prepare("original", day="2026-03-18"))
        self.assertEqual(len(self.charges.escalate_due(self.actor, "2026-05-01", request_id="due")), 1)
        self.assertEqual([row[:2] for row in self._reviews()], [("correction", "void_rebill")])

    def test_preparation_adds_encounter_review_beside_link_day_work(self):
        self.history["role-a"] = (ChargeHistory(DAY, "older", "second-charge", DUE),)
        self.charges.record_link_charges(self.actor, ["role-a"], ["role-b"], tokens=self.tokens, request_id="link")
        self.assertTrue(self._prepare("new-ref"))
        self.assertTrue(self._prepare("new-ref"))
        self.assertEqual([row[0] for row in self._reviews()], [None, "new-ref"])

    def test_preparation_advances_deadline_on_already_assessed_encounter(self):
        self._held(self._fact("clinical-fact", encounter_ref="encounter-1"))
        self.history["role-b"] = (ChargeHistory(DAY, "original", "prior-charge", "2026-05-01"),)
        self.assertTrue(self._prepare("encounter-1", actor=SimpleNamespace(practice_id="clinic", roster_id="other")))
        self.assertEqual(self._reviews(), [("clinical-fact", "same_date", "assignee", "2026-05-01", None)])

    def _work_encounters(self):
        rows = self.db.execute("SELECT name, audit_event, owner_roster FROM `tabRegistry Charge Reconciliation`")
        return {name: (self.events[event]["after"]["encounter_ref"], owner) for name, event, owner in rows}

    def test_source_fact_matching_another_encounter_does_not_absorb_it(self):
        self._held(self._fact("E2", encounter_ref="E1"))
        other = SimpleNamespace(practice_id="clinic", roster_id="other")
        self.assertTrue(self._prepare("E2", actor=other))
        rows = self._work_encounters()
        self.assertCountEqual(rows.values(), [("E1", "assignee"), ("E2", "other")])
        self.assertTrue(self._prepare("E1"))
        self.assertTrue(self._prepare("E2"))
        self.assertEqual(self._work_encounters(), rows)

    def test_source_fact_after_preparation_has_its_own_review(self):
        self.assertTrue(self._prepare("E2"))
        first = self._held(self._fact("E2", encounter_ref="E1"))
        rows = self._work_encounters()
        self.assertCountEqual(rows.values(), [("E1", "assignee"), ("E2", "assignee")])
        self.assertEqual(self._held(self._fact("E2", encounter_ref="E1")).name, first.name)
        self.assertTrue(self._prepare("E2"))
        self.assertEqual(self._work_encounters(), rows)

    def test_legacy_preparation_and_later_identically_named_fact_stay_separate(self):
        legacy = self.charges._record(self.actor, ("role-a", "role-b"), DAY, "same_date", DUE, tokens=self.tokens,
                                      request_id="legacy", fact_ref="E2", encounter_ref="E2", target_patient="role-a")
        result = self._fact("E2", encounter_ref="E1", filing_on="2026-05-01")
        earlier = self._held(result)
        self.assertNotEqual(earlier.name, legacy)
        self.assertEqual(self._fact("E2", encounter_ref="E1"), result)
        self.assertTrue(self._prepare("E2"))
        self.assertEqual(self._work(self.charges.WORK, legacy).filing_on, DUE)
        self.assertEqual(self.charges.escalate_due(self.actor, "2026-05-01", request_id="due"), [earlier.name])
        self.assertEqual(len(self._reviews()), 2)

    def test_later_fact_does_not_hide_preparation_deadline(self):
        self.assertTrue(self._prepare("shared"))
        self._held(self._fact("clinical-fact", encounter_ref="shared"))
        rows = self._work_encounters()
        self.assertEqual(len(rows), 2)
        self.history["role-b"] = (ChargeHistory(DAY, "original", "prior-charge", "2026-05-01"),)
        self.assertTrue(self._prepare("shared"))
        self.assertCountEqual(self.charges.escalate_due(self.actor, "2026-05-01", request_id="due"), rows)
        self.assertEqual(self._work_encounters(), rows)

    def test_fact_retry_uses_current_rows_and_authenticates_the_work_once(self):
        prior = self._fact("fact")
        self.audit.read_event_after.reset_mock()
        sql = self.charges.frappe.db.sql
        sql.reset_mock()
        self.assertEqual(self._fact("fact"), prior)
        self.assertEqual(self.audit.read_event_after.call_count, 1)
        lookups = [call.args[0] for call in sql.call_args_list if "fact_ref = %s" in call.args[0]]
        self.assertEqual(len(lookups), 1)
        self.assertIn("FOR UPDATE", lookups[0])

    def test_fact_lookup_keeps_current_holds_scoped_to_practice_and_patient(self):
        held = self._fact("fact")
        self.history["role-b"] = ()
        self.assertEqual(self._fact("fact", service_on="2026-03-18"), held)
        self.db.execute("UPDATE `tabRegistry Charge Reconciliation` SET practice='foreign'")
        self.assertEqual(self._fact("fact"), CLEAR)
        self.db.execute("UPDATE `tabRegistry Charge Reconciliation` SET practice='clinic',patient_a='other'")
        self.assertEqual(self._fact("fact"), CLEAR)

    def test_legacy_collision_verifies_both_events_once_before_updating_deadlines(self):
        self.charges._record(self.actor, ("role-a", "role-b"), DAY, "same_date", DUE, tokens=self.tokens,
                             request_id="legacy", fact_ref="E2", encounter_ref="E2", target_patient="role-a")
        alternate = self._held(self._fact("E2", encounter_ref="E1"))
        self.audit.read_event_after.reset_mock()
        self.assertEqual(self._held(self._fact("E2", encounter_ref="E1")).name, alternate.name)
        self.assertCountEqual([call.args[1] for call in self.audit.read_event_after.call_args_list], self.events)
        self.events[alternate.audit_event]["after"]["encounter_ref"] = "another"
        self.audit.AuditUnavailable = RuntimeError
        before = self.db.total_changes
        with self.assertRaisesRegex(RuntimeError, "encounter"):
            self._fact("E2", encounter_ref="E1", filing_on="2026-04-01")
        self.assertEqual(self.db.total_changes, before)

    def test_retired_encounter_mismatch_is_checked_once_on_fallback(self):
        self.patients["role-b"].update(active=False, deactivation_reason="duplicate")
        self._held(self._fact("original", encounter_ref="original", event="corrected"))
        self.history["role-b"] = ()
        self.audit.read_event_after.reset_mock()
        self.assertEqual(self._fact("original", encounter_ref="different"), CLEAR)
        self.assertEqual(self.audit.read_event_after.call_count, 1)

    def test_first_republication_after_split_is_held_until_the_pair_is_released(self):
        self._end()
        held = self._fact("after-split")
        row = self._held(held)
        self.assertEqual((row.kind, row.filing_on), ("same_date", DUE))
        self.assertEqual(self._fact("after-split"), held)
        self.assertEqual(self._fact("other-day", service_on="2026-03-18"), CLEAR)
        with self.assertRaisesRegex(ApiFault, "action_held"):
            self.charges.release_pair_work(self.actor, self.pair, [row.name], "review", request_id="early")
        self.assertEqual(self.charges.escalate_due(self.actor, DUE, request_id="due"), [row.name])
        self.assertEqual(self.charges.escalate_due(self.actor, DUE, request_id="retry"), [])
        self.assertEqual(self._fact("after-split"), held)
        # Supply the verified disposition. The Frappe test owns independent signer authorization.
        self.db.execute("UPDATE `tabRegistry Pair Protection` SET charge_state='released'")
        self.assertEqual(self._fact("after-split"), held)
        self.charges.release_pair_work(self.actor, self.pair, [row.name], "review", request_id="approved")
        self.assertEqual(self._fact("after-split"), CLEAR)

    def test_distinct_facts_keep_their_work_and_earliest_deadline(self):
        first = self._fact("first")
        second = self._fact("second", encounter_ref="replacement")
        self.assertNotEqual(self._held(first).name, self._held(second).name)
        self.assertEqual(self._fact("first", filing_on="2026-05-01"), first)
        self.assertEqual(self._fact("first", filing_on="2026-07-01"), first)
        self.assertEqual(self._held(first).filing_on, "2026-05-01")
        self.assertEqual(self.charges.escalate_due(self.actor, "2026-04-30", request_id="early"), [])
        self.assertEqual(self.charges.escalate_due(self.actor, "2026-05-01", request_id="due"), first["work_ids"])
        self.assertEqual(self._held(second).filing_on, DUE)
        self.assertIsNone(self._held(second).escalated_on)
        self.history["role-b"] = ()
        expected = {"status": "held", "work_ids": sorted(first["work_ids"] + second["work_ids"])}
        self.assertEqual(self._fact("third"), expected)
        self.assertEqual(self._fact("third"), expected)
        self.assertFalse(self.charges.billing_held("other-practice", "role-a", DAY, "republished", preview=True))

    def test_new_reference_cannot_clear_an_unresolved_same_day_hold(self):
        original = self._fact("first")
        row = self._held(original)
        self.assertEqual(row.kind, "same_date")
        self.history["role-b"] = ()
        self.assertTrue(self.charges.billing_held("clinic", "role-a", DAY, "new-encounter"))
        self.assertEqual(self._fact("second", encounter_ref="new-encounter"), original)
        self.assertEqual(self._fact("another-day", service_on="2026-03-18"), CLEAR)

    def test_bulk_preview_matches_individual_holds_without_writes(self):
        self.patients["role-b"].update(active=False, deactivation_reason="duplicate")
        self._held(self._fact("corrected", encounter_ref="original", event="corrected"))
        day = "2026-03-18"
        self.db.executemany(
            """INSERT INTO `tabRegistry Charge Reconciliation`
                (name, practice, kind, patient_a, patient_b, service_on, state) VALUES (?,?,?,?,?,?,?)""",
            [("active", "clinic", "same_date", "patient-2", "patient-3", day, "held"),
             ("other", "elsewhere", "same_date", "patient-4", "patient-5", day, "held"),
             ("released", "clinic", "same_date", "patient-6", "patient-7", day, "released"),
             ("yesterday", "clinic", "same_date", "patient-8", "patient-9", DAY, "held")],
        )
        checks = [("role-a", day, "original"), ("role-a", day, "different"), ("role-b", day, "original")]
        checks.extend((f"patient-{i}", day, f"visit-{i}") for i in range(97))
        expected = {item for item in checks if self.charges.billing_held("clinic", *item, preview=True)}
        self.assertEqual(expected, {checks[0], checks[5], checks[6]})
        sql = self.charges.frappe.db.sql
        sql.reset_mock()
        self.audit.read_event_after.reset_mock()
        changes = self.db.total_changes
        self.assertEqual(self.charges.preview_holds("clinic", []), set())
        sql.assert_not_called()
        self.assertEqual(self.charges.preview_holds("clinic", checks), expected)
        self.assertEqual(sql.call_count, 1)
        self.assertEqual(self.audit.read_event_after.call_count, 1)
        self.assertEqual(self.db.total_changes, changes)
        self.assertEqual(self.charges.preview_holds("clinic", [*checks, ("patient-8", DAY, "prior")]),
                         expected | {("patient-8", DAY, "prior")})

    def test_void_rebill_follows_the_encounter_across_a_new_reference_and_service_date(self):
        self.patients["role-b"].update(active=False, deactivation_reason="duplicate")
        held = self._fact("correction", encounter_ref="original", event="corrected")
        row = self._held(held)
        self.assertEqual(row.kind, "void_rebill")
        self.assertEqual(self.events[row.audit_event]["after"]["required_actions"],
                         ["reread_encounter", "void_or_credit_original", "rebill_staying"])
        self.history["role-b"] = ()
        changed = "2026-03-18"
        self.assertTrue(self.charges.billing_held("clinic", "role-a", changed, "original"))
        self.assertEqual(self._fact("reissued", encounter_ref="original", service_on=changed), held)
        self.assertEqual(self._fact("unrelated", encounter_ref="elsewhere"), CLEAR)
        self.assertFalse(self.charges.billing_held("clinic", "role-b", DAY, "original", preview=True))
        self.assertEqual(self._fact("inactive", patient_id="role-b", event="retracted"),
                         {"status": "pointer_only", "work_ids": []})
