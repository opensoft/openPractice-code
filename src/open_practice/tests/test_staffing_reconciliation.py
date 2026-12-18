"""T-17 and T-18 together on saved AP-10 bookings through the Session Desk."""

from datetime import datetime, timedelta
from http.server import ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
from unittest import TestCase
from uuid import uuid4
from zoneinfo import ZoneInfo

from open_practice.adp_adapter import ADPAttendanceAdapter, ADPAttendanceError
from open_practice.bamboohr_adapter import BambooHRAdapter, BambooHRRoster
from open_practice.session_desk import SessionDesk
from open_practice.session_desk_staffing import PROCEDURE_VISIT
from open_practice.staff_schedule_provider import OpenShiftRequest
from open_practice.tests import test_adp_adapter as adp, test_bamboohr_adapter as bamboo
from open_practice.tests.staff_provider_conformance import StaffingConformance
from open_practice.tests.test_staffing_demand import at


SERIES = "synthetic-clinic"
DAY = at(9, 10).date()
ZONE = ZoneInfo("America/Denver")


class StaffingReconciliationTest(TestCase):
    def serve(self, fixture):
        server = self.enterContext(ThreadingHTTPServer(("127.0.0.1", 0), fixture.handler()))
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        return f"http://127.0.0.1:{server.server_port}"

    def setUp(self):
        self.folder = Path(self.enterContext(TemporaryDirectory()))
        self.schedule = bamboo.BambooHRFixture()
        # The scheduler also has timesheet data. Only the ADP feed controls worked time in this pairing.
        self.schedule_origin = self.serve(self.schedule)
        self.cards = adp.SyntheticADP()
        self.time = ADPAttendanceAdapter(
            lambda: "synthetic-adp-token", origin=self.serve(self.cards),
            organization_oid="ORG-QA", manager_oid="AO-MANAGER", custom_filter="qa-team",
            roster_series=SERIES, location="clinic", window=adp.PERIOD, clock_zone=ZONE,
            pay_period_start=adp.PAY_PERIOD_START, workers=adp.WORKERS,
            allocation_sites={"DEN": "clinic", "AUR": "other"}, working_codes={"REGULAR_PAY"},
        )
        self.check = StaffingConformance(self, SERIES)
        self.request = OpenShiftRequest(uuid4().hex, "clinic", "RN", "procedure-qualified", adp.PROCEDURE, 1)
        self.reopen()
        self.ids = sorted(str(self.desk.book({
            "patient": patient, "location": "clinic", "mode": "in-person", "day": DAY.isoformat(),
            "time": "09:10", "visit_type": PROCEDURE_VISIT,
        })["id"]) for patient in ("demo-02", "demo-03"))
        self.assertEqual(len(set(self.ids)), 2)
        self.baseline = self.check.read(self.scheduler).published
        self.assertEqual({a.staff_id for a in self.baseline.assignments}, {adp.FIRST, adp.CALLOUT})
        self.schedule.shifts.pop()
        self.scheduler.post_open_shift(self.request)
        shift = self.schedule.shifts[-1]
        shift["employeeIds"] = [bamboo.FLOAT]
        self.claim = {
            "id": str(uuid4()), "shiftId": shift["id"], "employeeId": bamboo.FLOAT, "status": "pending",
        }
        self.schedule.claims.append(self.claim)
        self.cards.cards = [
            adp.card(adp.FIRST, adp.pair("FIRST", at(9, 10), at(9, 20))),
            adp.card(adp.FLOAT, adp.pair("FLOAT", at(9, 12), at(9, 20)), review="EmployeeApproved"),
        ]

    def reopen(self):
        self.desk = SessionDesk(self.folder / "appointments.sqlite")
        self.scheduler = BambooHRAdapter(
            lambda: "synthetic-bamboohr", BambooHRRoster(SERIES, bamboo.SCHEDULE, "clinic", adp.PERIOD, ZONE),
            origin=self.schedule_origin, workers=bamboo.WORKERS, history_path=self.folder / "rosters.sqlite",
        )

    def report(self, status, worked_gap):
        def read(location, day):
            self.assertEqual((location, day), ("clinic", DAY))
            roster = self.check.read(self.scheduler)
            result = self.check.observe(self.time.reconcile(SERIES, roster))
            self.assertEqual(result.published, self.baseline)
            self.assertEqual(result.revisions, roster.revisions)
            self.assertEqual(result.coverage_links, roster.coverage_links)
            self.check.expect_open_shift(result, self.request, status)
            planned = {adp.FIRST} if status == "pending" else {adp.FIRST, adp.FLOAT}
            self.assertEqual({a.staff_id for a in result.current.assignments}, planned)
            if worked_gap is not None:
                expected = {adp.FIRST} if worked_gap == 10 else {adp.FIRST, adp.FLOAT}
                self.assertEqual({a.staff_id for a in result.attendance.worked_intervals}, expected)
            return result

        row, = self.desk.staffing(DAY, read)
        demand, = row["demand"]
        bucket, = row["half_hour_demand"]
        self.assertEqual(demand["booking_ids"], self.ids)
        self.assertEqual((demand["headcount"], demand["staff_minutes"]), (2, 20))
        self.assertEqual(datetime.fromisoformat(demand["starts_at"]), at(9, 10))
        self.assertEqual(datetime.fromisoformat(demand["ends_at"]), at(9, 20))
        self.assertEqual((bucket["peak_headcount"], bucket["staff_minutes"]), (2, 20))
        self.assertEqual(row["coverage"]["published"], [])
        for key, minutes in (("revised", 10 if status == "pending" else 0), ("approved", worked_gap)):
            gaps = row["coverage"][key]
            if minutes is None:
                self.assertIsNone(gaps)
            elif not minutes:
                self.assertEqual(gaps, [])
            else:
                self.assertEqual(len(gaps), 1, f"{key} must show the shortage for both procedures")
                gap = gaps[0]
                self.assertEqual(gap["booking_ids"], self.ids)
                self.assertEqual((gap["headcount"], gap["staff_minutes"]), (1, minutes))
                self.assertEqual((gap["role"], gap["qualification"]), ("RN", "procedure-qualified"))
                self.assertEqual(datetime.fromisoformat(gap["starts_at"]), at(9, 10))
                self.assertEqual(datetime.fromisoformat(gap["ends_at"]), at(9, 10 + minutes))
        return row["coverage"]

    def test_time_approval_cannot_publish_a_replacement(self):
        self.report("pending", 10)
        self.cards.cards[1]["timeCards"][0]["reviewStatusCode"] = adp.code("ManagerApproved")
        self.report("pending", 2)
        self.claim["status"] = "approved"
        confirmed = self.report("confirmed", 2)
        self.assertEqual(confirmed["unresolved_attendance_exceptions"], 0)
        self.reopen()
        self.scheduler.post_open_shift(self.request)
        self.assertEqual(len(self.schedule.posts), 1)
        self.assertEqual(self.report("confirmed", 2), confirmed)
        self.schedule.claims.clear()
        self.report("pending", 2)

    def test_withdrawn_or_unavailable_attendance_never_changes_the_plan(self):
        self.claim["status"] = "approved"
        self.report("confirmed", 10)
        self.cards.cards[1] = adp.card(adp.FLOAT, adp.pair("FLOAT", at(9, 12), at(9, 20)))
        confirmed = self.report("confirmed", 2)
        self.cards.status = 503
        with self.assertRaisesRegex(ADPAttendanceError, "HTTP 503"):
            self.report("confirmed", 2)
        self.cards.status = 200
        self.assertEqual(self.report("confirmed", 2), confirmed)
        self.cards.cards[1]["timeCards"][0]["reviewStatusCode"] = adp.code("EmployeeApproved")
        self.report("confirmed", 10)
        self.cards.cards.clear()
        self.report("confirmed", None)
        self.cards.cards = [
            adp.card(staff, adp.pair(staff, at(9, 10), at(9, 20))) for staff in (adp.FIRST, adp.FLOAT)
        ]
        self.report("confirmed", 0)

    def test_approval_cutoff_and_site_conflicts_withhold_only_the_float(self):
        self.claim["status"] = "approved"
        late = adp.pair("FLOAT", at(9, 12), at(9, 20))
        self.cards.cards[1] = adp.card(adp.FLOAT, late)
        card = self.cards.cards[1]["timeCards"][0]
        card["timeCardApprovalTillDate"] = (DAY - timedelta(days=1)).isoformat()
        self.report("confirmed", 10)
        card["timeCardApprovalTillDate"] = DAY.isoformat()
        self.report("confirmed", 2)
        overlap = adp.pair("OTHER", at(9, 15), at(9, 25), site="AUR")
        self.cards.cards[1] = adp.card(adp.FLOAT, late, overlap)
        conflict = self.report("confirmed", 10)
        self.assertGreater(conflict["unresolved_attendance_exceptions"], 0)
        adjacent = adp.pair("OTHER", at(9, 20), at(9, 25), site="AUR")
        self.cards.cards[1] = adp.card(adp.FLOAT, late, adjacent)
        self.assertEqual(self.report("confirmed", 2)["unresolved_attendance_exceptions"], 0)
