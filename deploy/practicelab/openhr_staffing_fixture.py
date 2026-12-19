"""Loopback roster fixture for the disposable PracticeLab browser test."""

import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit


DAY = "2027-01-12"
SERIES = "synthetic-ap10-" + DAY
ROSTER = "/api/resource/OpenPractice Roster Revision"
ATTENDANCE = "/api/resource/OpenPractice Attendance Reconciliation"
ATTENDANCE_EXCEPTION = "synthetic-review-reference"
STATE_DIRECTORY = ".practicelab-staffing-fixture"
OUTAGE = f"{STATE_DIRECTORY}/unavailable"
RECEIPT = f"{STATE_DIRECTORY}/outage-read"
AUTHORIZATION = "token synthetic-ap10-key:synthetic-ap10-secret"


def roster():
    return {
        "name": "synthetic-published-roster",
        "roster_series": SERIES,
        "docstatus": 1,
        "sequence_number": 1,
        "recorded_at_iso": f"{DAY}T08:00:00-07:00",
        "modified_by": "synthetic-openhr-manager",
        "reason": "Published synthetic staffing",
        "assignments_json": json.dumps([
            {
                "staff_id": identifier, "location": "clinic",
                "role": "RN", "qualification": "procedure-qualified",
                "starts_at": f"{DAY}T09:10:00-07:00", "ends_at": f"{DAY}T09:20:00-07:00",
            }
            for identifier in ("synthetic-rn-1", "synthetic-rn-2")
        ]),
    }


def approved_attendance(document):
    worked = json.loads(document["assignments_json"])
    worked[1]["starts_at"] = f"{DAY}T09:12:30-07:00"
    return {
        "name": "synthetic-approved-attendance", "roster_revision": document["name"],
        "docstatus": 1, "sequence_number": 1,
        "worked_intervals_json": json.dumps(worked), "exceptions_json": json.dumps([ATTENDANCE_EXCEPTION]),
    }


class StaffingFixture(BaseHTTPRequestHandler):
    def log_message(self, *_):
        # The smoke assertion uses a receipt for 503s and needs no per-request log.
        pass

    def _send(self, data):
        body = json.dumps({"data": data}).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        request = urlsplit(self.path)
        path = unquote(request.path)
        if path == "/ready":
            self._send("ready")
            return
        if self.headers.get("Authorization") != AUTHORIZATION:
            self.send_error(403)
            return
        document = roster()
        attendance = approved_attendance(document)
        if path in (ROSTER, ATTENDANCE):
            query = parse_qs(request.query)
            filters = json.loads(query.get("filters", ["[]"])[0])
            expected = (
                [["roster_series", "=", SERIES], ["docstatus", "=", 1]]
                if path == ROSTER
                else [["roster_revision", "=", document["name"]], ["docstatus", "=", 1]]
            )
            if filters != expected:
                self.send_error(400)
                return
            if Path(OUTAGE).is_file():
                Path(RECEIPT).touch()
                self.send_error(503)
                return
            record = document if path == ROSTER else attendance
            try:
                fields = json.loads(query.get("fields", ['["name"]'])[0])
                start = int(query.get("limit_start", ["0"])[0])
                size = int(query.get("limit_page_length", ["20"])[0])
                if not isinstance(fields, list) or not fields or start < 0 or size < 1:
                    raise ValueError
                row = {field: record[field] for field in fields}
            except (KeyError, TypeError, ValueError):
                self.send_error(400)
                return
            # Each scoped feed has one revision. Readers verify the empty page after it.
            self._send([row] if start == 0 else [])
        elif path == f"{ROSTER}/{document['name']}" and not request.query:
            self._send(document)
        elif path == f"{ATTENDANCE}/{attendance['name']}" and not request.query:
            self._send(attendance)
        else:
            self.send_error(404)


if __name__ == "__main__":
    Path(STATE_DIRECTORY).mkdir(mode=0o700)
    with ThreadingHTTPServer(("127.0.0.1", 8012), StaffingFixture) as server:
        server.serve_forever()
