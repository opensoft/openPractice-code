"""Three work dates must fit the registry budget without losing evidence checks."""

import json
from unittest import TestCase
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from open_practice.openhr_adapter import ATTENDANCE, ROSTER, FrappeClient, OpenHRAdapter, OpenHRError
from open_practice.tests.test_openhr_adapter import TestResources, serve_resources


class WorkDateReadTest(TestCase):
    def test_final_recheck_rejects_late_duplicate_first_submission(self):
        client = FrappeClient(self.url, "service", "test")
        adapter = OpenHRAdapter(client)
        request = client.request
        for kind, first, count in ((ROSTER, "today-roster-1", 5), (ATTENDANCE, "today-approval-1", 2)):
            records = self.resources.records[kind]
            duplicate = {**records[first], "name": "a-hidden-duplicate"}
            for limit in (1, count):
                with self.subTest(kind=kind, cap=limit), patch.dict(records):
                    self.resources.page_cap = kind, limit

                    def change_on_next_date(path):
                        query = parse_qs(urlsplit(path).query)
                        if query and json.loads(query["filters"][0])[0][2] == "following":
                            records[duplicate["name"]] = duplicate
                        return request(path)

                    with patch.object(client, "request", side_effect=change_on_next_date):
                        with self.assertRaises(OpenHRError):
                            adapter.get_staffing_batch(("today", "following"))
                    self.assertIn(duplicate["name"], records)

    def test_filtered_name_lookup_is_not_an_entire_roster(self):
        client = FrappeClient(self.url, "service", "test")
        filters = [["roster_series", "=", "today"], ["docstatus", "=", 1], ["sequence_number", "=", 2]]
        self.assertEqual(list(client.names(ROSTER, filters)), ["today-roster-2"])

    def test_server_cap_hides_duplicate_revision_one(self):
        client = FrappeClient(self.url, "service", "test")
        original = client.request

        def limited(path, **kwargs):
            query = parse_qs(urlsplit(path).query)
            if not query:
                return original(path, **kwargs)
            offset = int(query["limit_start"][0])
            if "roster_series" in query["filters"][0] and offset == 5:
                return [{"name": "duplicate", "sequence_number": 1}]
            return original(path, **kwargs)[:1]

        with patch.object(client, "request", side_effect=limited), self.assertRaises(OpenHRError):
            OpenHRAdapter(client).get_staffing("today")

    def test_hidden_duplicate_is_rejected_for_rosters_and_approved_hours(self):
        client = FrappeClient(self.url, "service", "test")
        adapter = OpenHRAdapter(client)
        for kind, first, last in ((ROSTER, "today-roster-1", 5), (ATTENDANCE, "today-approval-1", 2)):
            records = self.resources.records[kind]
            for limit in (1, last):
                with self.subTest(kind=kind, limit=limit):
                    self.resources.page_cap = kind, limit
                    self.assertEqual(adapter.get_staffing("today").current.reference, "today-roster-5")
                    duplicate = {**records[first], "name": "a-hidden-duplicate"}
                    with patch.dict(records, {duplicate["name"]: duplicate}), self.assertRaises(OpenHRError):
                        adapter.get_staffing("today")

    def test_duplicate_only_revision_is_rejected_even_when_page_cap_is_one(self):
        client = FrappeClient(self.url, "service", "test")
        records = self.resources.records[ROSTER]
        first = records["today-roster-1"]
        self.resources.page_cap = ROSTER, 1
        with patch.dict(records, {first["name"]: first, "a-second": {**first, "name": "a-second"}}, clear=True):
            with self.assertRaises(OpenHRError):
                OpenHRAdapter(client).get_staffing("today")

    def setUp(self):
        store = {ROSTER: {}, ATTENDANCE: {}}
        self.series = ("previous", "today", "following")
        for day in self.series:
            for number in range(1, 6):
                revision = f"{day}-roster-{number}"
                store[ROSTER][revision] = {
                    "name": revision, "docstatus": 1, "sequence_number": number, "roster_series": day,
                    "recorded_at_iso": f"2026-12-15T09:0{number}:00-07:00", "modified_by": "manager",
                    "reason": "Synthetic revision", "assignments_json": "[]",
                }
            for number in (1, 2):
                approval = f"{day}-approval-{number}"
                store[ATTENDANCE][approval] = {
                    "name": approval, "docstatus": 1, "sequence_number": number, "roster_revision": revision,
                    "worked_intervals_json": "[]", "exceptions_json": json.dumps([approval]),
                }
        self.resources = TestResources(store, [])
        self.url = serve_resources(self, self.resources)

    def timed_read(self, latency_ms):
        elapsed = 0
        projections = []
        with patch("open_practice.openhr_adapter.monotonic", side_effect=lambda: elapsed / 1000):
            client = FrappeClient(self.url, "service", "test", timeout=2, total_timeout=6)
            send = client._opener.open

            def timed(request, **kwargs):
                nonlocal elapsed
                elapsed += latency_ms
                query = parse_qs(urlsplit(request.full_url).query)
                if query:
                    projections.append(set(json.loads(query["fields"][0])))
                return send(request, **kwargs)

            with patch.object(client._opener, "open", side_effect=timed):
                result = OpenHRAdapter(client).get_staffing_batch(self.series)
        return elapsed, projections, result

    def test_three_dates_read_only_staffing_fields_within_one_deadline(self):
        elapsed, projections, result = self.timed_read(200)
        # Each nonempty history has one final empty ID page, still
        # under the shared six-second three-date deadline at 200 ms per call.
        self.assertEqual(elapsed, 4800)
        self.assertLess(elapsed, 6000)
        shared = {"name", "docstatus", "sequence_number"}
        roster = shared | {"roster_series", "recorded_at_iso", "modified_by", "reason", "assignments_json"}
        attendance = shared | {"roster_revision", "worked_intervals_json", "exceptions_json"}
        identifiers = {"name", "sequence_number"}
        detailed = [identifiers, roster, identifiers, attendance]
        self.assertEqual(projections, detailed * 3 + [identifiers] * 12)
        for day, evidence in zip(self.series, result, strict=True):
            snapshots = (evidence.published, *evidence.revisions)
            self.assertEqual([r.reference for r in snapshots], [f"{day}-roster-{n}" for n in range(1, 6)])
            self.assertEqual(evidence.attendance.unresolved_exceptions, (f"{day}-approval-2",))
        with self.assertRaisesRegex(OpenHRError, "time budget"):
            self.timed_read(400)

    def test_capped_reads_withhold_incomplete_results_at_the_deadline(self):
        for kind, cap in ((ROSTER, 3), (ATTENDANCE, 1)):
            with self.subTest(kind=kind):
                self.resources.page_cap = kind, cap
                self.assertEqual(self.timed_read(100)[0], 3300)
                with self.assertRaisesRegex(OpenHRError, "time budget"):
                    self.timed_read(200)

    def test_native_attendance_readback_keeps_both_source_reports(self):
        client = FrappeClient(self.url, "service", "test")
        reports = OpenHRAdapter(client)._submitted(ATTENDANCE, "roster_revision", "today-roster-5")
        self.assertEqual([row["name"] for row in reports], ["today-approval-1", "today-approval-2"])
        self.assertEqual([json.loads(row["worked_intervals_json"]) for row in reports], [[], []])

    @patch("open_practice.openhr_adapter.PAGE_SIZE", 2)
    def test_projected_pages_must_match_the_full_ordered_listing(self):
        client = FrappeClient(self.url, "service", "test")
        adapter = OpenHRAdapter(client)
        self.assertEqual(adapter.get_staffing("today").current.reference, "today-roster-5")
        request = client.request
        for change in ("missing", "extra", "reversed", "scope", "status", "sequence", "field", "duplicate"):
            def corrupt(path):
                rows = request(path)
                if rows and rows[0]["name"] == "today-roster-3" and "assignments_json" in rows[0]:
                    if change == "missing":
                        rows.pop(0)
                    elif change == "extra":
                        rows.append(rows[0])
                    elif change == "reversed":
                        rows.reverse()
                    elif change == "scope":
                        rows[0]["roster_series"] = "another"
                    elif change == "status":
                        rows[0]["docstatus"] = 2
                    elif change == "sequence":
                        rows[0]["sequence_number"] = 2
                    elif change == "field":
                        del rows[0]["assignments_json"]
                    else:
                        rows[0]["name"] = "today-roster-2"
                return rows

            with self.subTest(change=change), patch.object(client, "request", side_effect=corrupt):
                with self.assertRaises(OpenHRError):
                    adapter.get_staffing("today")

    @patch("open_practice.openhr_adapter.PAGE_SIZE", 2)
    def test_reject_incomplete_or_invalid_history_before_showing_coverage(self):
        client = FrappeClient(self.url, "service", "test")
        adapter = OpenHRAdapter(client)
        request = client.request
        for change in ("early_end", "repeat", "boolean_status", "boolean_sequence", "float_sequence"):
            def corrupt(path):
                query = parse_qs(urlsplit(path).query)
                rows = request(path)
                if rows and "assignments_json" in rows[0]:
                    if query["limit_start"] == ["2"]:
                        if change == "early_end":
                            return []
                        if change == "repeat":
                            return request(path.replace("limit_start=2", "limit_start=0"))
                    if rows[-1]["sequence_number"] == 1:
                        if change == "boolean_status":
                            rows[-1]["docstatus"] = True
                        elif change == "boolean_sequence":
                            rows[-1]["sequence_number"] = True
                        elif change == "float_sequence":
                            rows[-1]["sequence_number"] = 1.0
                return rows

            with self.subTest(change=change), patch.object(client, "request", side_effect=corrupt):
                with self.assertRaises(OpenHRError):
                    adapter.get_staffing("today")

    @patch("open_practice.openhr_adapter.PAGE_SIZE", 2)
    def test_listing_multiple_roster_series_preserves_all_published_ids(self):
        client = FrappeClient(self.url, "service", "test")
        self.assertEqual(
            list(client.names(ROSTER, [["docstatus", "=", 1]])),
            [f"{day}-roster-{n}" for n in range(1, 6) for day in sorted(self.series)],
        )

    def test_multiple_rows_cannot_claim_to_be_the_first_submission(self):
        client = FrappeClient(self.url, "service", "test")
        request = client.request

        def duplicate_first(path):
            rows = request(path)
            if rows and "assignments_json" in rows[-1]:
                rows.append({**rows[-1], "name": "extra-first"})
            return rows

        with patch.object(client, "request", side_effect=duplicate_first), self.assertRaises(OpenHRError):
            OpenHRAdapter(client).get_staffing("today")
