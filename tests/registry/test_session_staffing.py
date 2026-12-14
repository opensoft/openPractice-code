"""The registry Session Desk must feed AP-10 without consulting a staff provider."""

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


class RegistryStaffingTest(TestCase):
    def setUp(self):
        self.scope = dict(practice_id="practice", office_id="office", day="2026-12-14")
        self.booking = dict(self.scope, time="09:10", patient_id="alice", location_id="clinic", mode="in-person")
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
               for patient in ("alice", "bob")]
        self.book(patient_id="carol", location_id="alf", mode="telemedicine", visit_type=PROCEDURE_VISIT)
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

    def test_retries_keep_one_procedure_and_cannot_change_the_saved_type(self):
        class SavedRow(dict):
            __getattr__ = dict.__getitem__

        original = self.book(visit_type=PROCEDURE_VISIT)
        saved = SavedRow(self.saved[original["appointment_id"]])
        self.site.db.get_values.return_value = [saved]
        self.site.db.get_value.side_effect = None
        self.site.db.get_value.return_value = saved
        self.assertEqual(self.book(visit_type=PROCEDURE_VISIT), original)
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
        self.book(location_id="alf", patient_id="bob", visit_type=PROCEDURE_VISIT)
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
