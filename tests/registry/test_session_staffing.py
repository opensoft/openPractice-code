"""Registry demand remains local. Coverage requires an explicit, scoped openHR read."""

from copy import deepcopy
from importlib import import_module
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

import open_practice
import open_practice.registry as registry
from open_practice.registry.transport import ApiFault
from open_practice.session_desk_staffing import PROCEDURE_VISIT, STANDARD_VISIT, VISIT_REQUIREMENTS


with patch.dict(vars(open_practice)), patch.dict(vars(registry)), patch.dict("sys.modules", {"frappe": Mock()}):
    sessions = import_module("open_practice.registry.sessions")
    receipts = sessions.receipts


class ClinicianListTest(TestCase):
    def test_malformed_entries_fail_closed_and_duplicate_names_remain_distinct(self):
        records = [SimpleNamespace(provider_id=key, legal_name_json=name) for key, name in (
            ("p1", '{"single":"Test Name"}'), ("p2", '{"given":"Test","family":"Name"}'),
            ("p3", '{"single":"Test Name (p1)"}'), ("p4", '{}'), ("p5", 'bad'), ("p6", None),
        )]
        with patch.object(sessions.frappe.db, "sql", return_value=records):
            choices = sessions._clinicians("practice")
            self.assertEqual({item["provider_id"] for item in choices}, {"p1", "p2", "p3"})
            self.assertEqual(len({item["label"] for item in choices}), 3)
            self.assertFalse(sessions._clinicians("practice", selected="p4"))
            self.assertFalse(sessions._clinicians("practice", selected="P1"))


class BookingReceiptTest(TestCase):
    """Real booking and receipt logic, with only the backing site simulated."""

    def setUp(self):
        self.payload = dict(practice_id="practice", office_id="office", patient_id="synthetic-alice",
                            location_id="clinic", provider_id="clinician", mode="in-person", day="2026-12-14",
                            time="09:10")
        self.actor = SimpleNamespace(practice_id="practice", roster_id="scheduler")
        self.site = Mock(conf={"open_practice_practicelab": 1})
        self.site.session.user = "scheduler"
        self.site.request.headers = {"Idempotency-Key": "synthetic-attempt"}
        self.visits = {}
        self.receipts = {}
        self.site.db.get_value.side_effect = self.read
        self.site.db.get_values.side_effect = self.find
        self.site.get_doc.side_effect = self.document
        for module in (sessions, sessions.desk, receipts):
            self.enterContext(patch.object(module, "frappe", self.site))
        self.enterContext(patch.object(sessions.audit, "_master_key", return_value=bytes(32)))
        self.audit = self.enterContext(patch.object(sessions.audit, "record_event"))
        self.authorize = self.enterContext(patch.object(sessions, "authorize_request", return_value=self.actor))
        self.enterContext(patch.object(sessions, "_location_rows", return_value=[
            SimpleNamespace(location_id="clinic", kind="clinic"), SimpleNamespace(location_id="alf", kind="alf"),
        ]))
        self.clinicians = self.enterContext(patch.object(sessions, "_clinicians", return_value=[{"provider_id": "clinician"}]))
        self.active = self.enterContext(patch.object(sessions.lifecycle, "allows_activity", return_value=True))

    class Row(dict):
        __getattr__ = dict.__getitem__

    def document(self, fields):
        def insert(*, set_name, ignore_permissions):
            bucket = self.receipts if fields["doctype"] == receipts.TYPE else self.visits
            self.assertNotIn(set_name, bucket)
            bucket[set_name] = self.Row(name=set_name, **fields)
        return SimpleNamespace(insert=insert)

    def read(self, doctype, filters, fields, *, for_update, **kwargs):
        self.assertTrue(for_update)
        if doctype == receipts.TYPE:
            row = self.receipts.get(filters)
            return row.get(fields) if row and isinstance(fields, str) else row
        self.assertEqual(doctype, sessions.desk.APPOINTMENT)
        return self.visits.get(filters["name"])

    def find(self, doctype, filters, fields, *, as_dict, for_update):
        self.assertTrue(as_dict and for_update)
        self.assertEqual(doctype, sessions.desk.APPOINTMENT)
        return [visit for visit in self.visits.values() if
                all(visit[k] == v for k, v in filters.items() if k != "slot")
                and visit.slot.startswith(filters["slot"][1].rstrip("%"))]

    def book(self, **fields):
        return sessions.book_session({**self.payload, **fields}, self.actor.practice_id, "synthetic-request")

    def reject(self, status, code, **changes):
        with self.assertRaises(ApiFault) as denied:
            self.book(**changes)
        self.assertEqual((denied.exception.status, denied.exception.code), (status, code))

    def test_missing_or_malformed_key_does_not_write(self):
        for key in (None, "", "two keys", "a,b", "x" * 141):
            self.site.request.headers = {} if key is None else {"Idempotency-Key": key}
            self.reject(400, "invalid_request")
        self.assertFalse(self.visits or self.receipts)
        self.audit.assert_not_called()

    def test_lost_reply_cannot_create_another_visit_by_changing_one_field(self):
        original = self.book()
        for change in (dict(time="09:11"), dict(day="2026-12-15"), dict(office_id="other-office"),
                       dict(location_id="alf"), dict(patient_id="synthetic-bob"), dict(mode="telemedicine"),
                       dict(provider_id="replacement"), dict(visit_type=PROCEDURE_VISIT)):
            with self.subTest(change=change):
                self.reject(409, "idempotency_conflict", **change)
        self.assertEqual(self.book(visit_type=STANDARD_VISIT), original)
        self.assertEqual(len(self.visits), 1)
        name, = self.receipts
        self.assertRegex(name, r"^[a-f0-9]{64}$")
        row = self.receipts[name]
        self.assertEqual(set(row), {"name", "doctype", "patient_id", "intent_digest", "result_ref"})
        self.assertRegex(row.intent_digest, r"^[a-f0-9]{64}$")
        self.assertEqual(row.result_ref, original["appointment_id"])

    def test_replay_rechecks_current_permissions_activity_and_clinician(self):
        original = self.book()
        self.authorize.side_effect = ApiFault(403, "permission_denied")
        self.reject(403, "permission_denied")
        self.authorize.side_effect = None
        self.active.return_value = False
        self.reject(409, "patient_inactive")
        self.active.return_value = True
        self.clinicians.return_value = []
        self.reject(404, "not_found")
        self.assertEqual(list(self.visits), [original["appointment_id"]])
        self.assertEqual(self.audit.call_count, 1)

    def test_retry_reads_current_stage_and_cannot_recreate_or_substitute_a_visit(self):
        ref = self.book()["appointment_id"]
        visit = self.visits[ref]
        visit["events"] = '[{"stage":"scheduled"},{"stage":"available"}]'
        self.assertEqual(self.book()["stage"], "available")
        self.assertEqual(self.audit.call_count, 2)
        del self.visits[ref]
        self.reject(409, "session_conflict")
        self.assertFalse(self.visits)
        visit["name"] = "replacement"
        self.visits["replacement"] = visit
        self.reject(409, "session_conflict")

    def test_new_key_or_new_actor_still_respects_the_same_minute(self):
        first = self.book()
        self.actor.roster_id = "another-scheduler"
        second = self.book(time="09:11")
        self.assertNotEqual(first["appointment_id"], second["appointment_id"])
        self.site.request.headers["Idempotency-Key"] = "fresh"
        self.reject(409, "session_conflict", provider_id="different-clinician")
        self.assertEqual(self.book(), first)
        self.assertEqual(len(self.visits), 2)
        self.assertEqual(len(self.receipts), 3)


class RegistryStaffingTest(TestCase):
    def setUp(self):
        self.scope = dict(practice_id="practice", office_id="office", day="2026-12-14")
        self.booking = dict(self.scope, time="09:10", provider_id="clinician", patient_id="synthetic-alice", location_id="clinic", mode="in-person")
        self.site = Mock(conf={"open_practice_practicelab": 1})
        self.site.session.user = "synthetic-scheduler"
        for module in (sessions, sessions.desk):
            self.enterContext(patch.object(module, "frappe", self.site))
        self.authorize = self.enterContext(patch.object(sessions, "authorize_request"))
        self.audit = self.enterContext(patch.object(sessions.audit, "record_event"))
        self.site.db.sql.return_value = [
            SimpleNamespace(location_id="clinic", kind="clinic", label="Main office"),
            SimpleNamespace(location_id="alf", kind="alf", label="West residence"),
        ]
        self.enterContext(patch.object(sessions.lifecycle, "allows_activity", return_value=True))
        self.clinicians = self.enterContext(patch.object(
            sessions, "_clinicians", return_value=[{"provider_id": "clinician", "label": "Synthetic Clinician"}],
        ))
        self.enterContext(patch.object(sessions, "_booking_receipt", return_value=("receipt", "digest", None)))
        self.enterContext(patch.object(receipts, "record"))
        self.saved = {}
        self.site.db.get_values.return_value = []
        self.enterContext(patch.object(sessions.desk, "_insert", side_effect=self.insert))
        self.site.db.get_value.side_effect = lambda _, filters, *a, **kw: SimpleNamespace(**self.saved[filters["name"]])
        self.site.db.get_values.side_effect = self.fetch

    def insert(self, doctype, reference, **fields):
        self.assertEqual(doctype, sessions.desk.APPOINTMENT)
        self.saved[reference] = dict(fields, name=reference)

    def fetch(self, doctype, filters, fields, *, as_dict, for_update):
        self.assertTrue(as_dict and for_update)
        if "slot" in filters:
            return self.site.db.get_values.return_value
        self.assertEqual(doctype, sessions.desk.APPOINTMENT)
        self.assertEqual(filters["registry_practice"], "practice")
        self.assertEqual(filters["registry_office"], "office")
        self.assertNotIn("registry_patient", fields)
        self.assertIn("staffing_last_day", filters)
        self.assertIn("staffing_first_day", filters)
        return [{k: row[k] for k in fields} for row in self.saved.values()
                if row["staffing_first_day"] and row["staffing_first_day"] <= str(filters["staffing_first_day"][1])
                and row["staffing_last_day"] >= str(filters["staffing_last_day"][1])]

    def book(self, **overrides):
        return sessions.book_session({**self.booking, **overrides}, "practice", "synthetic-book")

    def report(self, **overrides):
        return sessions.session_demand({**self.scope, **overrides}, "practice", "synthetic-read")["locations"]

    def test_saved_procedures_feed_scoped_demand_even_when_hr_is_unavailable(self):
        self.assertEqual(self.book(patient_id="routine")["visit_type"], STANDARD_VISIT)
        self.assertEqual(self.report(), [])
        ids = [self.book(patient_id=patient, visit_type=PROCEDURE_VISIT)["appointment_id"]
               for patient in ("synthetic-alice", "synthetic-bob")]
        self.book(patient_id="synthetic-carol", location_id="alf", mode="telemedicine", visit_type=PROCEDURE_VISIT)
        with patch.dict(VISIT_REQUIREMENTS, {PROCEDURE_VISIT: ()}), patch.object(
            sessions.desk, "_openhr_staffing", side_effect=AssertionError("Do not read a legacy provider")
        ):
            results = self.report()
        self.authorize.assert_called_with(practice_id="practice", office_id="office",
                                          capability="session.schedule", for_update=True)
        locations = {row["location"]: row for row in results}
        self.assertEqual(set(locations), {"clinic", "alf"})
        self.assertEqual(locations["clinic"]["label"], "Main office")
        interval, = locations["clinic"]["demand"]
        self.assertEqual((interval["role"], interval["qualification"]), ("RN", "procedure-qualified"))
        self.assertEqual((interval["headcount"], interval["staff_minutes"]), (2, 20))
        self.assertEqual((interval["starts_at"][11:16], interval["ends_at"][11:16]), ("09:10", "09:20"))
        self.assertNotIn("booking_ids", interval)
        bucket, = locations["clinic"]["half_hour_demand"]
        self.assertEqual((bucket["peak_headcount"], bucket["staff_minutes"]), (2, 20))
        self.assertEqual(locations["alf"]["demand"][0]["headcount"], 1)
        self.assertEqual(self.audit.call_args.kwargs["action"], "session_demand")
        self.assertTrue(set(ids) <= set(self.audit.call_args.kwargs["subjects"]))

    def test_clinician_is_required_and_rechecked_at_save(self):
        no_provider = {key: value for key, value in self.booking.items() if key != "provider_id"}
        with self.assertRaises(ApiFault) as denied:
            sessions.book_session(no_provider, "practice", "no-provider")
        self.assertEqual(denied.exception.status, 400)
        self.clinicians.return_value = []
        with self.assertRaises(ApiFault) as absent:
            self.book(provider_id="inactive")
        self.clinicians.assert_called_once_with("practice", selected="inactive")
        self.assertEqual(absent.exception.code, "not_found")
        self.assertEqual(self.saved, {})
        self.audit.assert_not_called()

    def test_retries_keep_one_procedure_and_cannot_change_the_saved_type(self):
        class SavedRow(dict):
            __getattr__ = dict.__getitem__

        original = self.book(visit_type=PROCEDURE_VISIT)
        self.assertEqual(original["provider_id"], "clinician")
        saved = SavedRow(self.saved[original["appointment_id"]])
        self.site.db.get_values.return_value = [saved]
        self.site.db.get_value.side_effect = None
        self.site.db.get_value.return_value = saved
        self.assertEqual(self.book(visit_type=PROCEDURE_VISIT), original)
        self.clinicians.return_value = [{"provider_id": "backup", "label": "Other Clinician"}]
        with self.assertRaises(ApiFault) as switched:
            self.book(visit_type=PROCEDURE_VISIT, provider_id="backup")
        self.assertEqual(switched.exception.code, "session_conflict")
        self.assertEqual(saved["registry_provider"], "clinician")
        with self.assertRaises(ApiFault) as conflict:
            self.book()
        self.assertEqual((conflict.exception.status, conflict.exception.code), (409, "session_conflict"))
        site, = self.report()
        interval, = site["demand"]
        self.assertEqual((interval["headcount"], interval["staff_minutes"]), (1, 10))
        self.assertEqual(sum("staffing_last_day" in call.args[1]
                             for call in self.site.db.get_values.call_args_list), 1)
        sessions.desk._insert.assert_called_once()

    def test_procedure_spanning_midnight_counts_only_minutes_on_the_requested_day(self):
        self.book(time="23:55", visit_type=PROCEDURE_VISIT)
        for day in ("2026-12-14", "2026-12-15"):
            location, = self.report(day=day)
            self.assertEqual(location["demand"][0]["staff_minutes"], 5)
            self.assertEqual(location["half_hour_demand"][0]["staff_minutes"], 5)
        self.assertEqual(self.report(day="2026-12-16"), [])

    def test_same_name_facilities_use_consistent_distinct_labels(self):
        self.site.db.sql.return_value[1].label = "Main office"
        self.book(visit_type=PROCEDURE_VISIT)
        self.book(location_id="alf", visit_type=PROCEDURE_VISIT)
        self.book(location_id="alf", patient_id="synthetic-bob", visit_type=PROCEDURE_VISIT)
        demand = self.report()
        self.assertEqual({row["label"]: row["demand"][0]["headcount"] for row in demand},
                         {"Main office (clinic)": 1, "Main office (alf)": 2})
        self.site.db.sql.return_value = []
        self.assertEqual({row["label"] for row in self.report()}, {"Saved location (clinic)", "Saved location (alf)"})

    def test_a_registered_label_cannot_mask_a_disambiguated_location(self):
        self.site.db.sql.return_value[0].label = "Cliniqu\u00e9"
        self.site.db.sql.return_value[1].label = "Cliniqu\u0065\u0301"
        self.site.db.sql.return_value.append(SimpleNamespace(location_id="third", label="Cliniqu\u00e9 (clinic)"))
        rows = sessions._location_rows("office")
        self.assertEqual(len({sessions._location_key(row.label) for row in rows}), 3)
        self.assertTrue(rows[1].label.endswith("(alf)"))

    def test_rejects_unbookable_types_and_nonexistent_procedure_times(self):
        for change in ({"visit_type": "unknown"}, {"visit_type": []}, {"staffing_windows": []},
                       {"visit_type": PROCEDURE_VISIT, "day": "9999-12-31", "time": "23:55"},
                       {"visit_type": PROCEDURE_VISIT, "day": "2026-03-08", "time": "02:30"}):
            with self.subTest(change=change):
                with self.assertRaises(ApiFault) as failure:
                    self.book(**change)
                self.assertEqual(failure.exception.status, 400)
        self.assertFalse(self.saved)

    def test_report_requires_current_office_scheduling_access_and_canonical_date(self):
        for change in ({"day": None}, {"day": "20261214"}, {"day": "0001-01-01"},
                       {"day": "9999-12-31"}, {"location_id": "other"}):
            with self.subTest(change=change), self.assertRaises(ApiFault):
                self.report(**change)
        self.authorize.side_effect = PermissionError
        with self.assertRaises(PermissionError):
            self.report()
        self.site.db.get_values.assert_not_called()
        self.audit.assert_not_called()

    def configure_hr(self, *, real_adapter=False):
        from datetime import datetime
        from open_practice.staff_schedule_provider import StaffScheduleEvidence
        from open_practice.staffing_variance import TimeWindow
        from open_practice.tests.test_staffing_variance import rn_callout_scenario

        for patient in ("synthetic-alice", "synthetic-bob"):
            self.book(patient_id=patient, visit_type=PROCEDURE_VISIT)
        self.book(patient_id="synthetic-carol", location_id="alf", visit_type=PROCEDURE_VISIT)
        window = TimeWindow(datetime.fromisoformat("2026-12-14T09:10-07:00"),
                            datetime.fromisoformat("2026-12-14T09:20-07:00"))
        baseline, callout, revised, worked, _ = rn_callout_scenario(window, "clinic")
        self.pending = StaffScheduleEvidence(baseline, (callout,), None, ())
        self.confirmed = StaffScheduleEvidence(baseline, (callout, revised), worked, ())
        url = "https://hr.example.test"
        self.setup = SimpleNamespace(connection_status="Company connected", openhr_site=url, openhr_company="Group")
        self.config = dict(url=url, api_key="fixture", api_secret="fixture", company="Group",
                           series={"office": {"clinic": {self.scope["day"]: "series-1"}}})
        self.site.conf["open_practice_registry_openhr"] = {"practice": self.config}
        self.site.get_site_config.return_value = self.site.conf
        self.site.local.site = "registry.localhost"
        self.site.db.get_tables.return_value = []  # This acceptance site has no portal enrollment.

        def lookup(doctype, key, *_args, **_kw):
            if doctype == sessions.desk.APPOINTMENT:
                self.assertEqual((key["registry_office"], key["registry_practice"]), ("office", "practice"))
                return "booked"
            if doctype == "Registry Practice":
                return "setup"
            self.assertEqual((doctype, key), ("OpenPractice Practice Setup", "setup"))
            return self.setup

        self.site.db.get_value.side_effect = lookup
        if real_adapter:
            return
        self.reader = self.enterContext(patch.object(sessions.session_coverage, "OpenHRAdapter")).return_value
        self.reader.get_staffing.return_value = self.confirmed
        self.reader.get_staffing_batch.side_effect = lambda series: tuple(
            self.reader.get_staffing(key) for key in series
        )

    def check_hr(self, **kwargs):
        payload = dict(self.scope, coverage_location="clinic")
        payload.update(kwargs)
        evidence = sessions.prepare_coverage(payload, "practice")
        return self.finish_read(payload, evidence)

    def finish_read(self, payload, evidence):
        result = sessions.session_demand(payload, "practice", "synthetic-read", prepared=evidence)
        locations = {row["location"]: row for row in result["locations"]}
        self.assertIsNone(locations["alf"]["coverage"])
        self.assertEqual(locations["clinic"]["demand"][0]["staff_minutes"], 20)
        return locations["clinic"]["coverage"]

    def test_readback_protects_identifiers_and_keeps_three_independent_states(self):
        self.configure_hr()
        self.reader.get_staffing.side_effect = [self.pending, self.confirmed]
        pending = self.check_hr()
        self.reader.get_staffing.assert_called_once_with("series-1")
        self.assertEqual(pending["published"], [])
        self.assertIsNone(pending["approved"])
        gap, = pending["revised"]
        self.assertEqual((gap["headcount"], gap["staff_minutes"], gap["affected_visits"]), (1, 10, 2))
        actual = self.check_hr()
        self.assertEqual((actual["published"], actual["revised"]), ([], []))
        late, = actual["approved"]
        self.assertEqual((late["starts_at"][11:16], late["ends_at"][11:16]), ("09:10", "09:12"))
        self.assertEqual((late["staff_minutes"], late["affected_visits"]), (2, 2))
        self.assertEqual(actual["unresolved_attendance_exceptions"], 0)
        for value in ["booking_ids", "assigned-rn", "float-rn", "staff_id", *self.saved]:
            self.assertNotIn(value, str([pending, actual]))
        self.assertEqual(self.audit.call_args.kwargs["action"], "session_coverage")

    def test_unmapped_series_wrong_company_or_wrong_site_never_calls_openhr(self):
        self.configure_hr()
        self.assertIsNone(sessions.prepare_coverage(self.scope, "practice"))
        self.assertIsNone(self.check_hr(coverage_location="alf"))
        self.assertIsNone(self.check_hr(day="2026-12-14", coverage_location="other"))
        for item in [dict(company="Other"), dict(url="https://different.example.test"),
                     dict(series={}), dict(api_key=None)]:
            with self.subTest(item=item), patch.dict(self.config, item):
                self.assertIsNone(self.check_hr())
        self.reader.get_staffing.assert_not_called()

    def test_changed_setup_or_route_while_reading_discards_the_result(self):
        self.configure_hr()
        payload = dict(self.scope, coverage_location="clinic")
        evidence = sessions.prepare_coverage(payload, "practice")
        self.assertIsNotNone(evidence)
        with patch.object(self.setup, "openhr_company", "Other"):
            self.assertIsNone(self.finish_read(payload, evidence))
        with patch.dict(self.config["series"]["office"]["clinic"], {self.scope["day"]: "series-2"}):
            self.assertIsNone(self.finish_read(payload, evidence))
        self.assertIsNone(self.finish_read(dict(payload, coverage_location="alf"), evidence))
        self.assertIsNone(self.finish_read(dict(payload, coverage_location="clinic"), None))

    def test_stale_site_route_skips_provider_before_reading(self):
        self.configure_hr()
        self.site.get_site_config.return_value = {}
        self.assertIsNone(self.check_hr())
        self.reader.get_staffing_batch.assert_not_called()

    def test_worker_snapshot_cannot_mask_roster_remap_during_read(self):
        self.configure_hr()
        updated = deepcopy(self.site.conf)
        routes = updated["open_practice_registry_openhr"]["practice"]["series"]
        routes["office"]["clinic"][self.scope["day"]] = "series-2"
        self.site.get_site_config.side_effect = [self.site.conf, updated]
        self.assertIsNone(self.check_hr())
        self.reader.get_staffing.assert_called_once_with("series-1")

    def test_rotated_hr_account_discards_coverage(self):
        self.configure_hr()
        updated = deepcopy(self.site.conf)
        updated["open_practice_registry_openhr"]["practice"]["api_key"] = "replacement"
        self.site.get_site_config.side_effect = [self.site.conf, updated]
        self.assertIsNone(self.check_hr())

    def test_refreshing_both_views_cannot_reuse_previous_hr_credentials(self):
        self.configure_hr()
        payload = dict(self.scope, coverage_location="clinic")
        for field in ("api_key", "api_secret"):
            with self.subTest(field=field):
                evidence = sessions.prepare_coverage(payload, "practice")
                self.assertIsNotNone(evidence)
                with patch.dict(self.config, {field: "replacement"}):
                    self.assertIsNone(self.finish_read(payload, evidence))

    def test_unreadable_hr_route_does_not_hide_demand(self):
        self.configure_hr()
        self.site.get_site_config.side_effect = [self.site.conf, OSError("unavailable")]
        self.assertIsNone(self.check_hr())
        self.assertEqual(len(self.report()), 2)

    def test_provider_outage_does_not_claim_coverage_or_remove_demand(self):
        self.configure_hr()
        self.reader.get_staffing.side_effect = sessions.session_coverage.OpenHRError("unavailable")
        self.assertIsNone(self.check_hr())
        self.assertEqual(len(self.report()), 2)
        self.reader.get_staffing.assert_called_once_with("series-1")

    def test_office_access_revoked_while_openhr_reads_stops_the_response(self):
        self.configure_hr()
        self.audit.reset_mock()
        payload = dict(self.scope, coverage_location="clinic")
        evidence = sessions.prepare_coverage(payload, "practice")
        self.authorize.side_effect = PermissionError
        with self.assertRaises(PermissionError):
            self.finish_read(payload, evidence)
        self.audit.assert_not_called()

    def test_browser_cannot_choose_the_provider_or_series(self):
        self.configure_hr()
        for item in [dict(series="other"), dict(url="other"), dict(coverage_location=None),
                     dict(coverage_location=[]), dict(coverage_location=""), dict(day="bad")]:
            with self.subTest(item=item), self.assertRaises(ApiFault):
                self.check_hr(**item)
        self.reader.get_staffing.assert_not_called()

    def test_audit_disambiguates_the_selected_location_and_outcome(self):
        self.configure_hr()
        self.check_hr()
        clinic = self.audit.call_args.kwargs
        self.check_hr(coverage_location="alf")
        residence = self.audit.call_args.kwargs
        self.assertEqual(clinic["subjects"][-1], "clinic")
        self.assertEqual(residence["subjects"][-1], "alf")
        self.assertEqual(clinic["subjects"][:-1], residence["subjects"][:-1])
        self.assertEqual(clinic["after"], dict(day=self.scope["day"], available=True))
        self.assertEqual(residence["after"], dict(day=self.scope["day"], available=False))

    def test_url_change_with_stable_site_name_discards_the_response(self):
        self.configure_hr()
        self.config["site_name"] = self.setup.openhr_site = "hr.example.test"
        payload = dict(self.scope, coverage_location="clinic")
        evidence = sessions.prepare_coverage(payload, "practice")
        self.assertIsNotNone(evidence)
        self.config["url"] = "https://changed.example.test"
        self.assertIsNone(self.finish_read(payload, evidence))

    def _read_across_shift_change(self, change):
        """Read two or three dates while corrections arrive for an earlier date."""
        import json
        from dataclasses import replace
        from datetime import datetime

        from open_practice.openhr_adapter import ATTENDANCE, REQUEST, ROSTER, FrappeClient
        from open_practice.staff_schedule_provider import assignment_fields
        from open_practice.staffing_variance import TimeWindow
        from open_practice.tests.test_openhr_adapter import TestResources, serve_resources, submit

        self.configure_hr(real_adapter=True)
        previous = "previous"
        self.config["series"]["office"]["clinic"]["2026-12-13"] = previous
        resources = TestResources({key: {} for key in (ROSTER, ATTENDANCE, REQUEST)}, [])
        url = serve_resources(self, resources)
        self.setup.openhr_site = url
        self.config.update(url=url, api_key="service", api_secret="test")
        manager = FrappeClient(url, "manager", "test")
        first, second = self.confirmed.published.assignments
        overnight = replace(second, window=TimeWindow(
            datetime.fromisoformat("2026-12-13T22:00-07:00"), second.window.ends_at,
        ))

        def publish(series, sequence, assignments):
            return submit(manager, manager.create(ROSTER, {
                "roster_series": series, "sequence_number": sequence, "reason": "Synthetic change",
                "recorded_at_iso": f"2026-12-14T08:0{sequence}:00-07:00",
                "assignments_json": json.dumps([assignment_fields(item) for item in assignments]),
            }))["name"]

        def approve(revision, sequence, worked):
            submit(manager, manager.create(ATTENDANCE, {
                "roster_revision": revision, "sequence_number": sequence,
                "worked_intervals_json": json.dumps([assignment_fields(item) for item in worked]),
                "exceptions_json": "[]",
            }))

        today = publish("series-1", 1, (first,))
        prior = publish(previous, 1, (overnight,))
        trigger = previous
        view = "revised" if change == "roster" else "approved"
        if change == "first-approval":
            trigger = "following"
            self.config["series"]["office"]["clinic"]["2026-12-15"] = trigger
            publish(trigger, 1, ())
            approve(today, 1, (first,))
            self.assertIsNone(self.check_hr()["approved"])
        else:
            if change == "attendance":
                approve(today, 1, (first,))
                approve(prior, 1, ())
            else:
                publish(previous, 2, ())
            self.assertEqual(self.check_hr()[view][0]["staff_minutes"], 10)
        original = sessions.session_coverage.FrappeClient.names
        changed = False

        def change_between_dates(client, doctype, filters, **options):
            nonlocal changed
            if not changed and doctype == ROSTER and filters[0][2] == trigger:
                changed = True
                if change == "first-approval":
                    approve(prior, 1, ())
                elif change == "attendance":
                    approve(today, 2, ())
                    approve(prior, 2, (overnight,))
                else:
                    publish("series-1", 2, ())
                    publish(previous, 3, (overnight,))
            return original(client, doctype, filters, **options)

        with patch.object(sessions.session_coverage.FrappeClient, "names", change_between_dates):
            result = self.check_hr()
        self.assertTrue(changed)
        self.assertIsNone(result)
        self.assertFalse(self.audit.call_args.kwargs["after"]["available"])
        stable = self.check_hr()
        self.assertEqual(stable["published"], [])
        gap, = stable[view]
        self.assertEqual((gap["headcount"], gap["staff_minutes"], gap["affected_visits"]), (1, 10, 2))
        self.assertEqual((gap["starts_at"][11:16], gap["ends_at"][11:16]), ("09:10", "09:20"))

    def test_roster_change_between_work_dates_discards_mixed_coverage(self):
        self._read_across_shift_change("roster")

    def test_attendance_change_between_work_dates_discards_mixed_coverage(self):
        self._read_across_shift_change("attendance")

    def test_prior_day_first_approval_during_following_day_read_invalidates_all_three(self):
        self._read_across_shift_change("first-approval")

    def test_daytime_roster_does_not_prove_a_shortage_for_a_carry_in_procedure(self):
        self.configure_hr()
        prior = "2026-12-13"
        self.site.db.get_value.side_effect, lookup = (
            lambda _, filters, *a, **kw: SimpleNamespace(**self.saved[filters["name"]]),
            self.site.db.get_value.side_effect,
        )
        self.book(patient_id="midnight", day=prior, time="23:55", visit_type=PROCEDURE_VISIT)
        self.site.db.get_value.side_effect = lookup
        payload = dict(self.scope, coverage_location="clinic")
        evidence = sessions.prepare_coverage(payload, "practice")
        self.assertIsNotNone(evidence)
        rows = sessions.session_demand(payload, "practice", "midnight", prepared=evidence)["locations"]
        clinic, = [row for row in rows if row["location"] == "clinic"]
        self.assertEqual(sorted(row["staff_minutes"] for row in clinic["demand"]), [5, 20])
        self.assertIsNone(clinic["coverage"])

    def test_endpoint_authorizes_then_fetches_then_locks_setup_before_practice(self):
        self.configure_hr()
        site = self.site
        site.PermissionError = PermissionError
        site.whitelist.side_effect = lambda **options: lambda handler: handler
        site.request.args = {}
        site.request.mimetype = "application/json"
        site.request.get_json.return_value = {"request": dict(self.scope, coverage_location="clinic")}
        site.local.response = {}
        with patch.dict(vars(open_practice)), patch.dict(vars(registry)), patch.dict(
            "sys.modules", {"frappe": site, "frappe.utils": Mock()}
        ):
            api = import_module("open_practice.registry.api.v1")
        for key, value in dict(frappe=site, sessions=sessions, require_staff_session=Mock()).items():
            self.enterContext(patch.object(api, key, value))
        commit = self.enterContext(patch.object(api.audit, "commit_and_anchor"))
        preflight = self.enterContext(patch.object(api, "authorize_request", side_effect=PermissionError))
        self.assertEqual(api.session_demand()["code"], "permission_denied")
        self.reader.get_staffing.assert_not_called()
        commit.assert_not_called()

        order = []
        lookup = site.db.get_value.side_effect

        def observed(doctype, key, field, **kwargs):
            if kwargs.get("for_update"):
                order.append(doctype)
            if field == "name" and doctype == "Registry Practice":
                return "practice"
            return lookup(doctype, key, field, **kwargs)

        site.db.get_value.side_effect = observed
        preflight.side_effect = lambda **kw: order.append("preflight")
        self.authorize.side_effect = lambda **kw: order.append("reauthorized")
        self.reader.get_staffing.side_effect = lambda series: order.append("provider") or self.confirmed
        self.audit.side_effect = lambda *a, **kw: order.append("audit")
        result = api.session_demand()
        self.assertEqual(result["status"], "ok")
        self.assertEqual(order[:5], ["preflight", "provider", "OpenPractice Practice Setup",
                                    "Registry Practice", "reauthorized"])
        self.assertEqual(order[-1], "audit")
        commit.assert_called_once_with("practice")
        clinic, = [row for row in result["result"]["locations"] if row["location"] == "clinic"]
        self.assertEqual(clinic["coverage"]["approved"][0]["staff_minutes"], 2)

    def test_affected_procedures_match_saved_session_cards_only_for_the_gap(self):
        routine = self.book(patient_id="other")
        self.assertNotIn("visit_ref", routine)
        self.book(patient_id="later", time="10:10", visit_type=PROCEDURE_VISIT)
        self.configure_hr()
        alice = next(row for row in self.saved.values() if row["registry_patient"] == "synthetic-alice")
        alice["slot"] = "09:10-07:00"  # Legacy booking next to a canonical wall-clock slot.
        self.site.get_all.return_value = [SimpleNamespace(**row) for row in self.saved.values()]
        cards = sessions.list_sessions(self.scope, "practice", "review")["sessions"]
        expected = sorted(card["visit_ref"] for card in cards if card["patient_id"] in {"synthetic-alice", "synthetic-bob"})
        self.assertEqual(len(set(expected)), 2)
        for ref in expected:
            self.assertRegex(ref, r"^[0-9A-F]{4}(-[0-9A-F]{4}){3}$")
        self.reader.get_staffing.side_effect = [self.pending, self.confirmed]
        for gap in (self.check_hr()["revised"][0], self.check_hr()["approved"][0]):
            self.assertEqual(gap["affected_appointments"], [
                {"visit_ref": ref, "day": self.scope["day"], "time": "09:10"} for ref in expected
            ])
            self.assertEqual(gap["affected_visits"], 2)
        self.assertNotIn("affected_appointments", str(self.report()))
        self.assertEqual(alice["slot"], "09:10-07:00")

    def test_reference_is_stable_after_arrival_and_outside_the_audit_snapshot(self):
        visit = self.book(visit_type=PROCEDURE_VISIT)
        self.assertNotIn("visit_ref", self.audit.call_args.kwargs["after"])
        arrived = sessions.advance_session(
            {"practice_id": "practice", "office_id": "office", "appointment_id": visit["appointment_id"],
             "stage": visit["stage"]}, "practice", "advance",
        )
        self.assertEqual(arrived["stage"], "available")
        self.assertEqual(arrived["visit_ref"], visit["visit_ref"])
        for side in ("before", "after"):
            self.assertNotIn("visit_ref", self.audit.call_args.kwargs[side])

    def test_display_collision_keeps_the_gap_without_ambiguous_references(self):
        self.configure_hr()
        self.reader.get_staffing.return_value = self.pending
        with patch.object(sessions, "_visit_ref", return_value="ABCD-0000-0000-0001"):
            gap, = self.check_hr()["revised"]
        self.assertEqual((gap["staff_minutes"], gap["affected_visits"]), (10, 2))
        self.assertNotIn("affected_appointments", gap)
        self.assertNotIn("booking_ids", gap)

    def test_next_native_work_date_covers_evening_mountain_visit(self):
        from dataclasses import replace
        from datetime import datetime
        from open_practice.staff_schedule_provider import StaffScheduleEvidence
        from open_practice.staffing_variance import ApprovedAttendance, TimeWindow

        self.book(patient_id="evening", time="18:10", visit_type=PROCEDURE_VISIT)
        self.configure_hr()
        self.config["series"]["office"]["clinic"]["2026-12-15"] = "following"
        evening = TimeWindow(datetime.fromisoformat("2026-12-15T01:00+00:00"),
                             datetime.fromisoformat("2026-12-15T02:00+00:00"))
        assignment = replace(self.confirmed.published.assignments[0], staff_id="evening-rn", window=evening)
        roster = replace(self.confirmed.published, reference="following-published", assignments=(assignment,))
        worked = ApprovedAttendance(roster.reference, (assignment,))
        following = StaffScheduleEvidence(roster, (), worked, ())
        self.reader.get_staffing.side_effect = [self.confirmed, following]
        result = self.check_hr()
        self.reader.get_staffing_batch.assert_called_once_with(("series-1", "following"))
        self.assertEqual(result["published"], [])
        self.assertEqual(result["revised"], [])
        gap, = result["approved"]
        self.assertEqual((gap["starts_at"][11:16], gap["staff_minutes"]), ("09:10", 2))

    def test_overnight_staffing_covers_a_new_visit_and_previous_day_carry_in(self):
        from dataclasses import replace
        from datetime import datetime
        from open_practice.staff_schedule_provider import StaffScheduleEvidence
        from open_practice.staffing_variance import ApprovedAttendance, TimeWindow

        self.configure_hr()
        prior = "2026-12-13"
        self.config["series"]["office"]["clinic"][prior] = "previous"
        lookup = self.site.db.get_value.side_effect
        self.site.db.get_value.side_effect = lambda _, filters, *a, **kw: SimpleNamespace(**self.saved[filters["name"]])
        midnight = self.book(patient_id="midnight", day=prior, time="23:55", visit_type=PROCEDURE_VISIT)
        early = self.book(patient_id="early", time="00:10", visit_type=PROCEDURE_VISIT)
        self.site.db.get_value.side_effect = lookup
        night = TimeWindow(datetime.fromisoformat("2026-12-13T23:00-07:00"),
                           datetime.fromisoformat("2026-12-14T07:00-07:00"))
        assignment = replace(self.confirmed.published.assignments[0], staff_id="night-rn", window=night)
        roster = replace(self.confirmed.published, reference="previous-published", assignments=(assignment,))
        worked = ApprovedAttendance(roster.reference, (assignment,))
        previous = StaffScheduleEvidence(roster, (), worked, ())
        self.reader.get_staffing.side_effect = [self.confirmed, previous]
        payload = dict(self.scope, coverage_location="clinic")

        def coverage():
            evidence = sessions.prepare_coverage(payload, "practice")
            rows = sessions.session_demand(payload, "practice", "midnight", prepared=evidence)["locations"]
            clinic, = [row for row in rows if row["location"] == "clinic"]
            self.assertEqual(sorted(row["staff_minutes"] for row in clinic["demand"]), [5, 10, 20])
            return clinic["coverage"]

        result = coverage()
        self.assertEqual(result["published"], [])
        self.assertEqual(result["revised"], [])
        gap, = result["approved"]
        self.assertEqual((gap["starts_at"][11:16], gap["staff_minutes"]), ("09:10", 2))
        self.assertEqual([call.args[0] for call in self.reader.get_staffing.call_args_list], ["series-1", "previous"])
        self.reader.get_staffing.side_effect = [self.pending, previous]
        pending = coverage()
        self.assertEqual(pending["published"], [])
        gap, = pending["revised"]
        self.assertEqual((gap["starts_at"][11:16], gap["ends_at"][11:16], gap["headcount"],
                          gap["staff_minutes"], gap["affected_visits"]), ("09:10", "09:20", 1, 10, 2))
        self.assertIsNone(pending["approved"])
        # The provider reports exceptions for a whole reconciliation, without clock bounds.
        unresolved = replace(worked, unresolved_exceptions=("prior-day-shift",))
        self.reader.get_staffing.side_effect = [self.confirmed, replace(previous, attendance=unresolved)]
        result = coverage()
        self.assertEqual(result["unresolved_attendance_exceptions"], 1)
        self.assertEqual(result["approved"][0]["staff_minutes"], 2)
        removed = replace(roster, reference="removed-overnight", assignments=())
        report = ApprovedAttendance(removed.reference, (), ("missing-clock-out",))
        historical = replace(previous, revisions=(removed,), attendance=report)
        self.reader.get_staffing.side_effect = [self.confirmed, historical]
        missing = coverage()
        self.assertEqual(missing["unresolved_attendance_exceptions"], 1)
        for plan in ("revised", "approved"):
            gaps = {gap["starts_at"][11:16]: gap["affected_appointments"] for gap in missing[plan]}
            for start, card in (("00:00", midnight), ("00:10", early)):
                self.assertEqual(gaps[start], [{key: card[key] for key in ("visit_ref", "day", "time")}])
        self.reader.get_staffing.side_effect = [self.confirmed, replace(previous, attendance=None)]
        self.assertIsNone(coverage()["approved"])
        self.reader.get_staffing.side_effect = [self.confirmed, self.confirmed]
        self.assertIsNone(coverage())
        self.reader.get_staffing.side_effect = [self.confirmed, sessions.session_coverage.OpenHRError("down")]
        self.assertIsNone(coverage())
