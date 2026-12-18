"""Scoped session and billing handoff checks with a synthetic site and no live EHR."""

from datetime import datetime, timezone
from importlib import import_module
import json
import os
from types import SimpleNamespace
from unittest import TestCase, skipUnless
from unittest.mock import Mock, patch

import open_practice
import open_practice.registry as registry
from open_practice import documentation
from open_practice.mock_openchart import MockClinicalPeer, desk_encounter_reference, registry_flu_encounter_reference
from open_practice.registry.transport import ApiFault


# Isolate package attributes as well as sys.modules from other synthetic bench tests.
with patch.dict(vars(open_practice)), patch.dict(vars(registry)), patch.dict("sys.modules", {"frappe": Mock()}):
    desk_billing = import_module("open_practice.desk_billing")
    import_module("open_practice.frappe_session_desk")
    sessions = import_module("open_practice.registry.sessions")


class SignedHandoffTest(TestCase):
    def setUp(self):
        self.scope = {"practice_id": "clinic", "office_id": "office"}
        self.source = "visit-" + "1" * 64
        self.selected = dict(self.scope, appointment_id=self.source)
        self.visit = SimpleNamespace(
            name=self.source, registry_practice="clinic", registry_office="office",
            registry_patient="patient", day="2026-11-26", slot="09:10", location="alf",
            mode="in-person", events=json.dumps([{"stage": "ended"}]), stage="ended",
        )
        self.encounter = registry_flu_encounter_reference(
            self.source, self.visit.day, self.visit.slot, "BILLING-TEST-000001",
        )
        self.site = Mock()
        self.site.PermissionError = PermissionError
        self.site.get_site_config.side_effect = lambda: self.site.conf.copy()
        self.site.session.user = "synthetic-biller"
        self.site.get_roles.return_value = ["OpenPractice Test Biller"]
        self.site.conf = {
            "open_practice_practicelab": 1,
            "open_practice_novitas_test": 1,
            "open_practice_novitas_roster_mode": "approved-synthetic",
            "open_practice_novitas_registry": {
                "practice_id": "clinic", "subscribers": {"BILLING-TEST-000001": "patient"},
            },
            "open_practice_mock_unsigned_encounters": [self.encounter],
            "open_practice_test_filing_deadlines": {self.source: "2026-12-03T15:00:00-07:00"},
        }
        self.enterContext(patch.dict("sys.modules", frappe=self.site))
        for module in (sessions, sessions.desk, desk_billing):
            self.enterContext(patch.object(module, "frappe", self.site))
        self.authorize = self.enterContext(patch.object(sessions, "authorize_request"))
        self.audit = self.enterContext(patch.object(sessions.audit, "record_event"))
        self.enterContext(patch.object(sessions, "_location_rows", return_value=[]))
        self.enterContext(patch.object(sessions.lifecycle, "allows_activity", return_value=True))
        self.enterContext(patch.object(desk_billing, "resolve_staff_actor"))
        self.roster = self.enterContext(patch.object(desk_billing, "load_site_roster"))
        self.enterContext(patch.object(sessions.charge_reconciliation, "frappe", self.site))
        self.site.db.sql.return_value = []
        self.check_charge = self.enterContext(patch.object(
            sessions.charge_reconciliation, "billing_held", return_value=False,
        ))
        self.case = None
        self.site.db.get_value.side_effect = self.value
        self.site.db.set_value.side_effect = self.save
        self.site.get_all.side_effect = self.all_rows
        self.site.get_doc.side_effect = self.get_document

    def value(self, kind, *args, **kwargs):
        if kind == sessions.desk.APPOINTMENT:
            return self.visit
        self.assertEqual(kind, desk_billing.BILLING_CASE)
        return self.case

    def save(self, kind, name, values):
        self.assertEqual((kind, name), (sessions.desk.APPOINTMENT, self.source))
        vars(self.visit).update(values)

    def all_rows(self, kind, **kwargs):
        if kind == sessions.desk.APPOINTMENT:
            return [self.visit]
        self.assertEqual(kind, desk_billing.BILLING_CASE)
        return [self.case] if self.case else []

    def get_document(self, *args, **values):
        if args:
            self.assertEqual(args, (desk_billing.BILLING_CASE, self.case.name))
            return self.case
        self.assertIsNone(self.case)
        self.assertEqual(values["subscriber_ref"], "BILLING-TEST-000001")
        values.setdefault("docstatus", 0)
        self.case = SimpleNamespace(**values, name="OPC-000000001", claim_batch=None, insert=Mock(),
                                    flags=SimpleNamespace(), check_permission=Mock())
        return self.case

    def wrap(self):
        payload = dict(self.selected, stage="ended", chart_complete=True)
        return sessions.advance_session(payload, "clinic", "wrap")

    def reload_visit(self):
        with patch.object(sessions, "_clinicians", return_value=[]):
            return sessions.list_sessions(dict(self.scope, day=self.visit.day), "clinic", "read")["sessions"][0]

    def test_new_registry_mapping_cannot_show_ready_on_an_older_worker(self):
        self.visit.mode = "telemedicine"
        latest = self.site.conf.copy()
        del self.site.conf["open_practice_novitas_registry"]
        self.site.get_site_config.side_effect = lambda: latest
        for row in (self.wrap(), self.reload_visit()):
            self.assertFalse(row["ready_for_billing"])
            self.assertTrue(row["billing_check_required"])
            self.assertNotIn("billing_hold", row)
            self.assertNotIn("can_prepare_mock_billing", row)
        self.site.conf.update(latest)
        self.assertEqual(self.reload_visit()["billing_hold"], "flu_in_person_required")

    def test_configuration_change_or_failed_read_blocks_stale_billing_without_chart_lookup(self):
        self.wrap()
        for name, latest in (
            ("registry", {**self.site.conf, "open_practice_novitas_registry": {}}),
            ("exchange", {**self.site.conf, "ehr_exchange": {"links": {}}}),
            ("disabled", {**self.site.conf, "open_practice_novitas_test": 0}),
            ("missing", None), ("unreadable", OSError()), ("malformed", ValueError()),
        ):
            with self.subTest(state=name), patch.object(
                sessions, "registry_mock_subscribers", side_effect=AssertionError("stale subscriber lookup"),
            ):
                self.site.get_site_config.side_effect = latest if isinstance(latest, Exception) else lambda: latest
                row = self.reload_visit()
                self.assertFalse(row["ready_for_billing"])
                self.assertTrue(row["billing_check_required"])
                self.assertNotIn("filing_clock", row)
                self.assertNotIn("can_prepare_mock_billing", row)
                with self.assertRaises(ApiFault) as held:
                    sessions.prepare_mock_billing(self.selected, "clinic", "retry")
                self.assertEqual((held.exception.status, held.exception.code), (409, "action_held"))
                self.assertIsNone(self.case)

    def test_new_chart_settings_stop_an_unlinked_manual_draft(self):
        self.site.conf.pop("open_practice_mock_unsigned_encounters")
        self.site.conf["open_practice_manual_charge_entry"] = "unlinked"
        self.assertTrue(self.wrap()["manual_billing"])
        for key in ("open_practice_mock_clinical_facts", "open_practice_mock_inactive_links"):
            with self.subTest(key=key):
                self.site.get_site_config.side_effect = lambda: {**self.site.conf, key: {}}
                row = self.reload_visit()
                self.assertFalse(row["ready_for_billing"])
                self.assertNotIn("manual_billing", row)
                self.assertNotIn("can_prepare_mock_billing", row)
                with self.assertRaises(ApiFault) as held:
                    sessions.prepare_mock_billing(self.selected, "clinic", "manual")
                self.assertEqual((held.exception.status, held.exception.code), (409, "action_held"))
                self.assertIsNone(self.case)

    def test_numeric_capability_cannot_reuse_boolean_approval(self):
        key = "open_practice_mock_clinical_facts"
        self.site.conf[key] = {"billable_facts_supported": True}
        self.site.get_site_config.side_effect = lambda: {**self.site.conf, key: {"billable_facts_supported": 1}}
        with patch.object(sessions, "registry_mock_subscribers", side_effect=AssertionError("unexpected read")):
            self.assertTrue(self.wrap()["billing_check_required"])
            with self.assertRaises(ApiFault) as held:
                sessions.prepare_mock_billing(self.selected, "clinic", "numeric")
        self.assertEqual((held.exception.status, held.exception.code), (409, "action_held"))
        self.assertIsNone(self.case)

    def test_unrelated_site_change_does_not_block_telemedicine_hold(self):
        self.visit.mode = "telemedicine"
        self.site.get_site_config.side_effect = lambda: {**self.site.conf, "mail_server": "unrelated.invalid"}
        self.assertEqual(self.wrap()["billing_hold"], "flu_in_person_required")

    def test_telemedicine_wrap_explains_flu_hold_without_disclosing_chart_or_subscriber_state(self):
        self.visit.mode = "telemedicine"
        self.visit.registry_provider = "synthetic-provider"
        with patch.object(sessions, "registry_mock_subscribers", side_effect=AssertionError("subscriber lookup")):
            for row in (self.wrap(), self.reload_visit()):
                self.assertEqual(row["stage"], "wrapped")
                self.assertEqual(row["provider_id"], self.visit.registry_provider)
                self.assertFalse(row["ready_for_billing"])
                self.assertTrue(row["billing_check_required"])
                self.assertEqual(row["billing_hold"], "flu_in_person_required")
                for key in ("can_prepare_mock_billing", "billing_case_id", "filing_clock", "documentation_hold"):
                    self.assertNotIn(key, row)
        with self.assertRaises(ApiFault) as held:
            sessions.prepare_mock_billing(self.selected, "clinic", "cannot-prepare")
        self.assertEqual(held.exception.status, 409)
        self.assertIsNone(self.case)
        self.roster.assert_not_called()

    def test_telemedicine_status_is_specific_to_the_active_test_practice(self):
        self.visit.mode = "telemedicine"
        self.wrap()
        for settings in ({"open_practice_novitas_registry": {"practice_id": "other"}},
                         {"open_practice_novitas_test": 0}, {"open_practice_novitas_registry": None}):
            with self.subTest(settings=settings), patch.dict(self.site.conf, settings):
                row = self.reload_visit()
                self.assertTrue(row["ready_for_billing"])
                self.assertNotIn("billing_hold", row)

    def test_exchange_blocks_registry_rehearsal_including_a_stale_prepare_request(self):
        self.site.conf["open_practice_mock_unsigned_encounters"] = []
        self.wrap()
        self.assertTrue(self.reload_visit()["can_prepare_mock_billing"])
        for setting in (None, {}, {"role": "practice"}):
            with self.subTest(setting=setting), patch.dict(self.site.conf, ehr_exchange=setting), \
                    patch.object(desk_billing, "documentation_hold", side_effect=AssertionError("mock read")):
                visit = self.reload_visit()
                self.assertFalse(visit["ready_for_billing"])
                self.assertTrue(visit["billing_check_required"])
                self.assertNotIn("can_prepare_mock_billing", visit)
                with self.assertRaises(ApiFault) as denied:
                    sessions.prepare_mock_billing(self.selected, "clinic", "after-cutover")
                self.assertEqual(denied.exception.status, 403)
                self.site.get_doc.assert_not_called()

    def test_unsigned_at_wrap_and_on_reload_cannot_create_case_even_after_expiry(self):
        with patch.object(documentation, "datetime", wraps=datetime) as clock:
            clock.now.return_value = datetime(2027, 1, 1, tzinfo=timezone.utc)
            wrapped = self.wrap()
            event = self.audit.call_args.kwargs["after"]
            self.assertFalse(event["ready_for_billing"])
            self.assertNotIn("documentation_hold", event)
            for visit in (wrapped, self.reload_visit()):
                self.assertEqual(visit["stage"], "wrapped")
                self.assertFalse(visit["ready_for_billing"])
                self.assertNotIn("can_prepare_mock_billing", visit)
                self.assertEqual(visit["documentation_hold"], {
                    "status": "unsigned", "deadline_at": "2026-12-03T22:00:00Z", "remaining_seconds": 0,
                })
        with self.assertRaises(ApiFault) as rejected:
            sessions.prepare_mock_billing(self.selected, "clinic", "blocked")
        self.assertEqual((rejected.exception.status, rejected.exception.code), (409, "action_held"))
        self.site.get_doc.assert_not_called()
        self.roster.assert_not_called()

    def test_wrapped_visits_share_a_hold_read_after_documentation_checks(self):
        ids = {f"synthetic-{i}": f"patient-{i}" for i in range(100)}
        self.site.conf["open_practice_novitas_registry"]["subscribers"] = ids
        rows = [dict(stage="wrapped", mode="in-person", day=self.visit.day, time="09:10",
                     patient_id=pid, appointment_id=f"visit-{i}") for i, pid in enumerate(ids.values())]
        rows[-1]["mode"] = "telemedicine"
        rows[-2]["stage"] = "available"
        self.site.db.sql.return_value = [SimpleNamespace(
            name="held", patient_a="patient-2", patient_b="patient-3", kind="same_date", service_on=self.visit.day,
        )]

        def path(visit, day, time, subscriber, case):
            return None, visit, ({"status": "unsigned"} if visit == "visit-0" else None)

        with patch.object(sessions, "registry_billing_path", side_effect=path):
            sessions._apply_billing_status(rows, "clinic", "office")
        self.assertEqual(self.site.db.sql.call_count, 1)
        query, args = self.site.db.sql.call_args.args
        self.assertIn("FOR UPDATE", query)
        self.assertTrue({"clinic", self.visit.day, "patient-1", "patient-97"} <= set(args))
        self.assertTrue({"patient-0", "patient-98", "patient-99"}.isdisjoint(args))
        self.assertEqual(rows[0]["documentation_hold"], {"status": "unsigned"})
        self.assertEqual([i for i, row in enumerate(rows) if row.get("billing_check_required")], [2, 3, 99])
        self.assertEqual(rows[99]["billing_hold"], "flu_in_person_required")
        self.assertEqual(sum(bool(row.get("can_prepare_mock_billing")) for row in rows), 95)
        self.check_charge.assert_not_called()

    def test_same_day_hold_blocks_stale_preparation_and_hides_billing_action(self):
        self.site.conf["open_practice_mock_unsigned_encounters"].clear()
        self.assertTrue(self.wrap()["can_prepare_mock_billing"])
        self.check_charge.return_value = True
        self.site.db.sql.return_value = [SimpleNamespace(
            name="held", patient_a="patient", patient_b="other", kind="same_date", service_on=self.visit.day,
        )]
        result = sessions.prepare_mock_billing(self.selected, "clinic", "new-hold")
        self.assertIsInstance(result, sessions.charge_reconciliation.BillingHold)
        self.assertIsNone(self.case)
        row = self.reload_visit()
        self.assertFalse(row["ready_for_billing"])
        self.assertNotIn("can_prepare_mock_billing", row)
        self.assertNotIn("work_ids", row)

    def test_new_signature_allows_one_draft_and_rechecking_stale_screen_blocks_insert(self):
        unsigned = self.site.conf["open_practice_mock_unsigned_encounters"]
        unsigned.clear()
        self.assertTrue(self.wrap()["can_prepare_mock_billing"])
        unsigned.append(self.encounter)
        with self.assertRaises(ApiFault):
            sessions.prepare_mock_billing(self.selected, "clinic", "stale")
        self.assertIsNone(self.case)
        unsigned.clear()
        self.assertTrue(self.reload_visit()["ready_for_billing"])
        receipt = sessions.prepare_mock_billing(self.selected, "clinic", "ready")
        self.assertEqual(sessions.prepare_mock_billing(self.selected, "clinic", "retry"), receipt)
        self.site.get_doc.assert_called_with(desk_billing.BILLING_CASE, self.case.name, for_update=True)
        self.case.check_permission.assert_called_once_with("read")
        self.case.insert.assert_called_once_with()
        self.assertEqual(self.case.charges[0]["procedure_code"], "G0008")
        self.assertEqual(self.reload_visit()["billing_case_id"], receipt["billing_case_id"])

    def test_unsigned_chart_blocks_retry_of_existing_draft_until_signed_again(self):
        unsigned = self.site.conf["open_practice_mock_unsigned_encounters"]
        unsigned.clear()
        self.wrap()
        receipt = sessions.prepare_mock_billing(self.selected, "clinic", "initial")
        unsigned.append(self.encounter)
        self.assertEqual(self.reload_visit()["documentation_hold"]["status"], "unsigned")
        with self.assertRaises(ApiFault) as held:
            sessions.prepare_mock_billing(self.selected, "clinic", "stale-retry")
        self.assertEqual((held.exception.status, held.exception.code), (409, "action_held"))
        unsigned.clear()
        self.assertEqual(sessions.prepare_mock_billing(self.selected, "clinic", "signed-again"), receipt)
        self.case.insert.assert_called_once_with()

    def test_changed_or_ambiguous_subscriber_does_not_project_a_case_link(self):
        self.site.conf["open_practice_mock_unsigned_encounters"].clear()
        self.wrap()
        sessions.prepare_mock_billing(self.selected, "clinic", "ready")
        self.assertEqual(self.reload_visit()["billing_case_id"], self.case.name)
        self.case.registry_binding_sha256 = "different"
        blocked = self.reload_visit()
        self.assertNotIn("billing_case_id", blocked)
        self.assertNotIn("can_prepare_mock_billing", blocked)
        self.assertFalse(blocked["ready_for_billing"])
        self.assertTrue(blocked["billing_check_required"])
        self.case.registry_binding_sha256 = desk_billing.registry_binding_fingerprint("clinic", "patient")
        self.assertEqual(self.reload_visit()["billing_case_id"], self.case.name)
        ref = self.case.subscriber_ref
        config = self.site.conf["open_practice_novitas_registry"]
        for refs in ({"other": "patient"}, {ref: "patient", "other": "patient"},
                     {ref: "replacement", "other": "someone-else"}):
            config["subscribers"] = refs
            for source, status, released in (("Chart", 0, None), ("Chart", 1, "batch"),
                                              ("Manual", 1, None), ("Manual", 1, "batch")):
                with self.subTest(refs=refs, source=source, status=status, released=released):
                    self.case.charge_source, self.case.docstatus, self.case.claim_batch = source, status, released
                    row = self.reload_visit()
                    self.assertNotIn("billing_case_id", row)
                    self.assertNotIn("can_prepare_mock_billing", row)
                    self.assertFalse(row["ready_for_billing"])
                    self.assertTrue(row["billing_check_required"])

    def test_scheduler_does_not_read_chart_or_learn_filing_window(self):
        self.site.get_roles.return_value = []
        with patch("open_practice.mock_openchart.read_mock_response", side_effect=AssertionError("chart read")):
            for row in (self.wrap(), self.reload_visit()):
                self.assertNotIn("documentation_hold", row)
                self.assertNotIn("billing_case_id", row)
                self.assertFalse(row["ready_for_billing"])
            with self.assertRaises(ApiFault) as rejected:
                sessions.prepare_mock_billing(self.selected, "clinic", "unauthorized")
            self.assertEqual(rejected.exception.status, 403)

    def test_client_cannot_supply_a_signature_or_a_deadline(self):
        for field in ("chart_complete", "documentation_final", "filing_deadline"):
            with self.assertRaises(ApiFault) as rejected:
                sessions.prepare_mock_billing({**self.selected, field: True}, "clinic", "extra-field")
            self.assertEqual(rejected.exception.status, 400)
        self.site.get_doc.assert_not_called()

    def test_legacy_practicelab_desk_checks_the_same_gate_before_inserting(self):
        self.site.conf["open_practice_novitas_roster_mode"] = "rehearsal"
        appointment = dict(patient="demo-01", stage="wrapped", location="clinic",
                           mode="in-person", day=self.visit.day, slot=self.visit.slot)
        self.site.db.get_value.side_effect = [appointment, None]
        self.site.conf["open_practice_mock_unsigned_encounters"] = [desk_encounter_reference(appointment)]
        with self.assertRaisesRegex(ValueError, "signed clinical documentation"):
            desk_billing.start_mock_billing("legacy")
        self.site.get_doc.assert_not_called()

    def test_legacy_list_keeps_the_hold_private_and_rechecks_on_reload(self):
        self.site.conf["open_practice_novitas_roster_mode"] = "rehearsal"
        row = dict(id="legacy", patient="demo-01", stage="wrapped", location="clinic",
                   mode="in-person", day=self.visit.day, time=self.visit.slot, ready_for_billing=True)
        encounter = desk_encounter_reference({**row, "slot": row["time"]})
        self.site.conf["open_practice_mock_unsigned_encounters"] = [encounter]
        self.enterContext(patch.object(sessions.desk, "_all", return_value=[]))
        self.enterContext(patch.object(sessions.desk, "_display_appointment", side_effect=lambda *_: row.copy()))
        held, = sessions.desk._appointments([row])
        self.assertEqual(held["documentation_hold"]["status"], "unsigned")
        self.assertFalse(held["ready_for_billing"])
        self.assertNotIn("mock_billing_available", held)
        self.site.get_roles.return_value = []
        with patch("open_practice.mock_openchart.read_mock_response", side_effect=AssertionError("chart read")):
            limited, = sessions.desk._appointments([row])
            self.assertNotIn("documentation_hold", limited)
            self.assertFalse(limited["ready_for_billing"])
        self.site.conf["open_practice_mock_unsigned_encounters"] = []
        self.site.get_roles.return_value = ["OpenPractice Test Biller"]
        ready, = sessions.desk._appointments([row])
        self.assertTrue(ready["ready_for_billing"] and ready["mock_billing_available"])

    @skipUnless(os.getenv("RATIFIED_CLINICAL_FACTS_SCHEMA"), "requires the ratified clinical-facts schema")
    def test_registry_rechecks_chart_capability_and_link_before_inserting(self):
        options = {"schema_path": os.environ["RATIFIED_CLINICAL_FACTS_SCHEMA"], "billable_facts_supported": False}
        self.site.conf["open_practice_mock_clinical_facts"] = options
        with patch("open_practice.mock_openchart.read_mock_response", side_effect=AssertionError("chart read")):
            self.assertEqual(self.wrap()["documentation_hold"]["status"], "unsupported")
            with self.assertRaises(ApiFault) as denied:
                sessions.prepare_mock_billing(self.selected, "clinic", "unsupported")
            self.assertEqual((denied.exception.status, denied.exception.code), (409, "action_held"))
            options["billable_facts_supported"] = True
            self.assertEqual(self.reload_visit()["documentation_hold"]["status"], "unsigned")
            self.site.get_doc.assert_not_called()

        self.site.conf["open_practice_mock_unsigned_encounters"] = []
        self.assertTrue(self.reload_visit()["can_prepare_mock_billing"])
        link = MockClinicalPeer(self.encounter, True).active_billing_session().link
        self.site.conf["open_practice_mock_inactive_links"] = [link.link_id]
        with self.assertRaises(ApiFault) as held:
            sessions.prepare_mock_billing(self.selected, "clinic", "revoked")
        self.assertEqual(held.exception.code, "action_held")
        self.site.get_doc.assert_not_called()
        self.site.conf["open_practice_mock_inactive_links"] = []
        case = sessions.prepare_mock_billing(self.selected, "clinic", "signed")
        self.assertEqual(sessions.prepare_mock_billing(self.selected, "clinic", "retry"), case)
        self.case.insert.assert_called_once_with()
        self.assertEqual(self.case.charges[0]["procedure_code"], "G0008")
        self.assertNotIn("documentation_hold", self.reload_visit())

    def test_unlinked_registration_opens_one_empty_manual_case_from_the_wrapped_session(self):
        self.site.conf.pop("open_practice_mock_unsigned_encounters")
        self.site.conf["open_practice_manual_charge_entry"] = "unlinked"
        with patch.object(desk_billing, "documentation_hold", side_effect=AssertionError("unlinked")):
            self.assertTrue(self.wrap()["manual_billing"])
            self.assertTrue(self.reload_visit()["can_prepare_mock_billing"])
            result = sessions.prepare_mock_billing(self.selected, "clinic", "manual")
            self.assertEqual(self.audit.call_args.kwargs["reason_code"], "manual_charge")
            self.assertIsNone(self.case.chart_encounter_ref)
            self.assertEqual(self.case.manual_visit_ref, self.source)
            self.assertEqual(self.case.charge_source, "Manual")
            self.assertEqual(self.case.service_date, self.visit.day)
            self.assertEqual(self.case.charges, [])
            self.assertEqual(self.reload_visit()["billing_case_id"], result["billing_case_id"])
            self.assertEqual(sessions.prepare_mock_billing(self.selected, "clinic", "retry"), result)
            self.case.insert.assert_called_once_with()
            self.site.get_roles.return_value = []
            self.assertNotIn("manual_billing", self.reload_visit())
            with self.assertRaises(ApiFault):
                sessions.prepare_mock_billing(self.selected, "clinic", "denied")

    @skipUnless(os.getenv("RATIFIED_CLINICAL_FACTS_SCHEMA"), "requires clinical capability")
    def test_explicit_manual_option_requires_capability_and_still_refuses_unsigned(self):
        self.site.conf.update(open_practice_manual_charge_entry="linked", open_practice_mock_clinical_facts={
            "schema_path": os.environ["RATIFIED_CLINICAL_FACTS_SCHEMA"], "billable_facts_supported": False,
        })
        wrapped = self.wrap()
        self.assertNotIn("manual_billing", wrapped)
        self.assertEqual(wrapped["documentation_hold"]["status"], "unsigned")
        self.assertEqual(self.reload_visit()["documentation_hold"]["deadline_at"], "2026-12-03T22:00:00Z")
        with self.assertRaises(ApiFault):
            sessions.prepare_mock_billing(self.selected, "clinic", "unsigned")
        self.site.conf["open_practice_mock_unsigned_encounters"] = []
        self.assertTrue(self.reload_visit()["manual_billing"])
        with patch("open_practice.mock_openchart.read_mock_response", side_effect=AssertionError("clinical read")):
            sessions.prepare_mock_billing(self.selected, "clinic", "manual")
        self.assertEqual(self.case.chart_encounter_ref, self.encounter)
        self.assertEqual(self.case.manual_visit_ref, self.encounter)
        self.assertEqual(self.case.charges, [])
        self.site.conf["open_practice_mock_unsigned_encounters"] = [self.encounter]
        held = self.reload_visit()
        self.assertEqual(held["documentation_hold"]["status"], "unsigned")
        self.assertFalse(held["ready_for_billing"])
        with self.assertRaises(ApiFault):
            sessions.prepare_mock_billing(self.selected, "clinic", "stale-manual")
        self.site.conf["open_practice_mock_unsigned_encounters"] = []
        self.site.conf["open_practice_mock_clinical_facts"]["billable_facts_supported"] = True
        self.assertFalse(self.reload_visit()["ready_for_billing"])
        with self.assertRaises(ApiFault):
            sessions.prepare_mock_billing(self.selected, "clinic", "stale-source")
        self.assertEqual(self.case.charge_source, "Manual")
        self.case.insert.assert_called_once_with()
