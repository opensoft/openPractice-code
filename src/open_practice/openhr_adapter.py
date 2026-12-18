"""Read the openHR scheduling projections over Frappe REST for AP-11."""

import json
from time import monotonic
from http.client import HTTPException
from datetime import datetime
from urllib.error import HTTPError
from urllib.parse import quote, urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from open_practice.staff_schedule_provider import OpenShiftRequest
from open_practice.staff_schedule_provider import StaffScheduleEvidence as OpenHRStaffing
from open_practice.staffing_variance import ApprovedAttendance, RosterSnapshot, StaffingAssignment, TimeWindow


ROSTER = "OpenPractice Roster Revision"
ATTENDANCE = "OpenPractice Attendance Reconciliation"
REQUEST = "OpenPractice Coverage Request"
PAGE_SIZE = 50


class OpenHRError(RuntimeError):
    """openHR is unavailable or returned invalid scheduling evidence."""


class FrappeHTTPError(OpenHRError):
    def __init__(self, status):
        super().__init__(f"openHR REST returned HTTP {status}.")
        self.status = status


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class FrappeClient:
    """Call a single Frappe origin with the caller's API token."""

    def __init__(self, base_url, api_key, api_secret, *, timeout=10, total_timeout=None, site_name=None,
                 allow_practicelab_qa=False):
        url = urlsplit(base_url)
        secure = url.scheme == "https" or (
            url.scheme == "http" and url.hostname in ("127.0.0.1", "::1", "localhost")
        )
        private_qa = (
            allow_practicelab_qa and base_url == "http://practicelab-backend:8000"
            and site_name == "openhr.practicelab.internal"
        )
        if not (secure or private_qa) or not url.netloc or url.username or url.password or url.query or url.fragment:
            raise ValueError("Use an HTTPS openHR URL or a local test URL.")
        if not api_key or not api_secret:
            raise ValueError("An openHR API key and secret are required.")
        self._url = base_url.rstrip("/")
        self._headers = {"Authorization": f"token {api_key}:{api_secret}", "Accept": "application/json"}
        if site_name:
            self._headers["X-Frappe-Site-Name"] = site_name
        self._timeout = timeout
        self._deadline = monotonic() + total_timeout if total_timeout is not None else None
        self._opener = build_opener(_NoRedirect)

    def _time_left(self):
        if self._deadline is None:
            return self._timeout
        remaining = self._deadline - monotonic()
        if remaining <= 0:
            raise OpenHRError("The openHR read exceeded its time budget.")
        return min(self._timeout, remaining)

    def _response_json(self, response):
        if self._deadline is None:
            return json.load(response)
        body = bytearray()
        while True:
            self._time_left()
            part = response.read1(65536)
            if not part:
                break
            body.extend(part)
        self._time_left()
        result = json.loads(body)
        self._time_left()
        return result

    def request(self, path, *, method="GET", values=None, response_key="data"):
        if not path.startswith("/api/"):
            raise ValueError("Expected a Frappe API path.")
        headers = dict(self._headers)
        body = None
        if values is not None:
            headers["Content-Type"] = "application/json"
            body = json.dumps(values).encode("utf-8")
        request = Request(self._url + path, data=body, method=method, headers=headers)
        try:
            with self._opener.open(request, timeout=self._time_left()) as response:
                return self._response_json(response)[response_key]
        except HTTPError as error:
            with error:
                raise FrappeHTTPError(error.code) from None
        except (OSError, HTTPException):
            raise OpenHRError("Could not reach openHR.") from None
        except (ValueError, KeyError, TypeError):
            raise OpenHRError("openHR returned an invalid REST response.") from None

    @staticmethod
    def _resource(doctype, name=None):
        path = "/api/resource/" + quote(doctype, safe="")
        return path if name is None else path + "/" + quote(name, safe="")

    def get(self, doctype, name):
        return self.request(self._resource(doctype, name))

    def create(self, doctype, values):
        return self.request(self._resource(doctype), method="POST", values=values)

    def names(self, doctype, filters, *, verify_end=True):
        # A cross-series listing can contain several independent revision 1s.
        scope = {ROSTER: "roster_series", ATTENDANCE: "roster_revision"}.get(doctype)
        if (
            scope and isinstance(filters, list) and len(filters) == 2
            and ["docstatus", "=", 1] in filters
            and any(
                isinstance(term, (list, tuple)) and len(term) == 3 and term[0] == scope and term[1] == "="
                for term in filters
            )
        ):
            rows = self.rows(doctype, filters, ("name", "sequence_number"), verify_end=verify_end)
        else:
            pages = self._pages(doctype, filters, ("name",), "sequence_number asc, name asc")
            rows = (row for page in pages for row in page)
        return (row["name"] for row in rows)

    def _pages(self, doctype, filters, fields, order):
        seen = set()
        while True:
            query = urlencode({
                "filters": json.dumps(filters),
                "fields": json.dumps(fields),
                "order_by": order,
                "limit_start": len(seen),
                "limit_page_length": PAGE_SIZE,
            })
            rows = self.request(self._resource(doctype) + "?" + query)
            if not isinstance(rows, list) or len(rows) > PAGE_SIZE or any(
                not isinstance(row, dict) or not isinstance(row.get("name"), str)
                or not row["name"] or any(field not in row for field in fields)
                for row in rows
            ):
                raise OpenHRError("openHR returned an invalid list of documents.")
            if not rows:
                return
            for row in rows:
                if row["name"] in seen:
                    raise OpenHRError("openHR returned a repeated submission.")
                seen.add(row["name"])
            yield rows

    def rows(self, doctype, filters, fields, *, verify_end=True):
        # The final check must read past revision 1. A page cap can hide a
        # conflicting first submission, even one added during a batch read.
        # Earlier reads can stop at 1 only when a complete check will follow.
        history = []
        for page in self._pages(doctype, filters, fields, "sequence_number desc, name desc"):
            for row in page:
                sequence = row["sequence_number"]
                if type(sequence) is not int or sequence < 1 or (
                    history and sequence != history[-1]["sequence_number"] - 1
                ):
                    raise OpenHRError("openHR returned an inconsistent submission sequence.")
                history.append(row)
            if not verify_end and history[-1]["sequence_number"] == 1:
                break
        if history and history[-1]["sequence_number"] != 1:
            raise OpenHRError("openHR returned an incomplete submission history.")
        yield from reversed(history)


def _submitted_filters(scope_field, scope):
    return [[scope_field, "=", scope], ["docstatus", "=", 1]]


def _json_array(document, field):
    items = json.loads(document[field])
    if not isinstance(items, list):
        raise ValueError(f"Expected an array for {field}.")
    return items


def _assignment(row):
    workforce_fields = (row["staff_id"], row["location"], row["role"], row["qualification"])
    if any(not isinstance(value, str) or not value.strip() for value in workforce_fields):
        raise ValueError("An assignment needs a staff reference, site, role and qualification.")
    return StaffingAssignment(
        *workforce_fields,
        TimeWindow(datetime.fromisoformat(row["starts_at"]), datetime.fromisoformat(row["ends_at"])),
    )


class OpenHRAdapter:
    """Translate submitted HR documents into the existing AP-11 records."""

    def __init__(self, client: FrappeClient):
        self._client = client

    def post_open_shift(self, request: OpenShiftRequest) -> None:
        """Send workforce requirements only. A successful post leaves coverage pending."""
        fields = request.as_provider_message()["data"]
        values = {
            "correlation_id": fields["correlation_id"],
            "location_ref": fields["location"],
            "staff_role": fields["role"],
            "qualification": fields["qualification"],
            "starts_at_iso": fields["starts_at"],
            "ends_at_iso": fields["ends_at"],
            "headcount": fields["headcount"],
        }
        try:
            document = self._client.get(REQUEST, request.correlation_id)
        except FrappeHTTPError as error:
            if error.status != 404:
                raise
            try:
                document = self._client.create(REQUEST, values)
            except FrappeHTTPError as problem:
                if problem.status not in (409, 417, 500):
                    raise
                # Frappe can report duplicate names when two callers retry concurrently.
                try:
                    document = self._client.get(REQUEST, request.correlation_id)
                except FrappeHTTPError as readback_error:
                    if readback_error.status == 404:
                        raise problem from None
                    raise
        if not isinstance(document, dict):
            raise OpenHRError("openHR returned an invalid coverage request.")
        if document.get("name") != request.correlation_id or any(document.get(k) != v for k, v in values.items()):
            raise OpenHRError("The coverage request reference is already bound to different requirements.")

    def _submitted(self, doctype, scope_field, scope, *, recheck=False):
        filters = _submitted_filters(scope_field, scope)
        names = list(self._client.names(doctype, filters, verify_end=False))
        if not names:
            return []
        # Read only the projection in pages. Match every ID against the first
        # listing before the final whole-batch recheck, including page boundaries.
        fields = {
            ROSTER: ("recorded_at_iso", "modified_by", "reason", "assignments_json"),
            ATTENDANCE: ("worked_intervals_json", "exceptions_json"),
        }[doctype]
        columns = ("name", scope_field, "docstatus", "sequence_number", *fields)
        rows = self._client.rows(doctype, filters, columns, verify_end=not recheck)
        documents = []
        for position, (name, doc) in enumerate(zip(names, rows, strict=True), start=1):
            if (
                type(doc["docstatus"]) is not int or doc["docstatus"] != 1
                or doc[scope_field] != scope or doc["sequence_number"] != position
                or doc["name"] != name
            ):
                raise ValueError("The submitted evidence must form a continuous sequence for the requested scope.")
            documents.append(doc)
        return documents

    def _require_current(self, doctype, scope_field, scope, expected_names):
        # Submitted projections are immutable. Recheck their ordered IDs, including an empty feed.
        filters = _submitted_filters(scope_field, scope)
        if list(self._client.names(doctype, filters)) != expected_names:
            raise OpenHRError("openHR staffing evidence changed during the read.")

    def get_staffing(self, roster_series: str) -> OpenHRStaffing:
        """Read one roster series and its latest reconciliation for the current revision."""
        return self.get_staffing_batch((roster_series,))[0]

    def get_staffing_batch(self, series: tuple[str, ...]) -> tuple[OpenHRStaffing, ...]:
        """Verify the combined work dates against one consistent view of openHR."""
        try:
            reads = [self._read_staffing(key) for key in series]
            # A change to an earlier day can otherwise hide a gap while we read
            # an overnight shift. Bracket the whole batch, including empty feeds.
            for key, staffing, roster_ids, attendance_ids in reversed(reads):
                self._require_current(ATTENDANCE, "roster_revision", staffing.current.reference, attendance_ids)
                self._require_current(ROSTER, "roster_series", key, roster_ids)
            return tuple(staffing for _, staffing, _, _ in reads)
        except (KeyError, TypeError, ValueError, AttributeError):
            raise OpenHRError("openHR returned invalid roster or approved attendance evidence.") from None

    def _read_staffing(self, roster_series):
        documents = self._submitted(ROSTER, "roster_series", roster_series, recheck=True)
        if not documents:
            raise OpenHRError("openHR has no published roster for this series.")
        snapshots = []
        for doc in documents:
            rows = _json_array(doc, "assignments_json")
            assignments = tuple(map(_assignment, rows))
            snapshots.append(RosterSnapshot(
                doc["name"], datetime.fromisoformat(doc["recorded_at_iso"]), doc["modified_by"], doc["reason"], assignments,
            ))
        if snapshots != sorted(snapshots, key=lambda snapshot: snapshot.recorded_at):
            raise ValueError("Roster timestamps must be in revision order.")
        links = ()
        if len(snapshots) > 1:
            links = tuple(
                (row["coverage_request"], assignment)
                for row, assignment in zip(rows, assignments, strict=True)
                if row.get("coverage_request")
            )
        records = self._submitted(ATTENDANCE, "roster_revision", snapshots[-1].reference, recheck=True)
        attendance = None
        if records:
            record = records[-1]
            exceptions = _json_array(record, "exceptions_json")
            if any(not isinstance(reference, str) or not reference for reference in exceptions):
                raise ValueError("Attendance exceptions must be nonempty references.")
            attendance = ApprovedAttendance(
                record["roster_revision"],
                tuple(map(_assignment, _json_array(record, "worked_intervals_json"))),
                tuple(exceptions),
            )
        staffing = OpenHRStaffing(snapshots[0], tuple(snapshots[1:]), attendance, links)
        # Keep only the IDs needed to recheck these immutable feeds across work dates.
        roster_ids = [snapshot.reference for snapshot in snapshots]
        attendance_ids = [record["name"] for record in records]
        return roster_series, staffing, roster_ids, attendance_ids
