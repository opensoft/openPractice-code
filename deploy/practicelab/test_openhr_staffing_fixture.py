"""Check the PracticeLab staffing fixture with the real openHR adapter on loopback."""

import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
from unittest import TestCase
from unittest.mock import patch
from urllib.parse import quote, urlencode

import openhr_staffing_fixture as fixture
from open_practice.openhr_adapter import ATTENDANCE, ROSTER, FrappeClient, FrappeHTTPError, OpenHRAdapter


class StaffingFixtureTest(TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.outage = Path(directory.name) / "unavailable"
        self.receipt = Path(directory.name) / "outage-read"
        files = patch.multiple(fixture, OUTAGE=self.outage, RECEIPT=self.receipt)
        files.start()
        self.addCleanup(files.stop)
        server = fixture.ThreadingHTTPServer(("127.0.0.1", 0), fixture.StaffingFixture)
        self.addCleanup(server.server_close)
        worker = Thread(target=server.serve_forever, args=(0.025,))
        worker.start()
        self.addCleanup(worker.join)
        self.addCleanup(server.shutdown)
        key, secret = fixture.AUTHORIZATION.removeprefix("token ").split(":", 1)
        self.client = FrappeClient(f"http://127.0.0.1:{server.server_port}", key, secret)
        self.adapter = OpenHRAdapter(self.client)

    def test_both_feeds_project_only_requested_columns_and_end_after_one_row(self):
        roster = fixture.roster()
        for doctype, scope, record in (
            (ROSTER, "roster_series", roster),
            (ATTENDANCE, "roster_revision", fixture.approved_attendance(roster)),
        ):
            with self.subTest(doctype=doctype):
                query = urlencode({
                    "filters": json.dumps([[scope, "=", record[scope]], ["docstatus", "=", 1]]),
                    "fields": json.dumps(["name", "sequence_number"]),
                    "limit_page_length": 1,
                })
                url = "/api/resource/" + quote(doctype) + "?" + query
                self.assertEqual(self.client.request(url), [{"name": record["name"], "sequence_number": 1}])
                self.assertEqual(self.client.request(url + "&limit_start=1"), [])

    def test_published_staffing_and_approved_attendance_survive_an_outage(self):
        original = self.adapter.get_staffing(fixture.SERIES)
        self.assertEqual(len(original.current.assignments), 2)
        attendance = original.attendance
        self.assertEqual(attendance.unresolved_exceptions, (fixture.ATTENDANCE_EXCEPTION,))
        starts = sorted(row.window.starts_at for row in attendance.worked_intervals)
        self.assertEqual((starts[1] - starts[0]).total_seconds(), 150)
        self.outage.touch()
        with self.assertRaises(FrappeHTTPError) as outage:
            self.adapter.get_staffing(fixture.SERIES)
        self.assertEqual(outage.exception.status, 503)
        self.assertTrue(self.receipt.is_file())
        self.outage.unlink()
        self.assertEqual(self.adapter.get_staffing(fixture.SERIES), original)

    def test_unconfigured_series_stays_out_of_scope(self):
        with self.assertRaises(FrappeHTTPError) as refused:
            self.adapter.get_staffing("unknown-series")
        self.assertEqual(refused.exception.status, 400)
