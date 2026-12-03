"""Read timesheets from the company-scoped Gusto App Integrations API."""

import json
import re
from http.client import HTTPException
from urllib.error import HTTPError
from urllib.parse import urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener
from uuid import UUID


DEMO_ORIGIN = "https://api.gusto-demo.com"
PRODUCTION_ORIGIN = "https://api.gusto.com"
API_VERSION = "2026-06-15"


class GustoTimeError(RuntimeError):
    """The Gusto timesheet feed is unavailable or invalid."""


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class GustoTimeClient:
    """Read company timesheets with a version accepted by the registered Gusto app."""

    def __init__(self, company_uuid, token_provider, *, origin=DEMO_ORIGIN, timeout=10, api_version=API_VERSION):
        self.company_uuid = str(UUID(company_uuid))
        target = urlsplit(origin)
        loopback = (
            target.scheme == "http" and target.hostname in ("127.0.0.1", "::1", "localhost")
            and not (target.username or target.password or target.path or target.query or target.fragment)
        )
        if origin not in (DEMO_ORIGIN, PRODUCTION_ORIGIN) and not loopback:
            raise ValueError("Use a Gusto API origin or a loopback test origin.")
        self._url = f"{origin}/v1/companies/{self.company_uuid}/time_tracking/time_sheets"
        self._token_provider = token_provider
        self._timeout = timeout
        self._api_version = api_version
        self._opener = build_opener(_NoRedirect)

    def _page(self, page):
        try:
            token = self._token_provider(self.company_uuid)
        except Exception:
            raise GustoTimeError("The company-scoped Gusto token is unavailable.") from None
        if not isinstance(token, str) or not re.fullmatch(r"[A-Za-z0-9._~+/=\-]+", token):
            raise GustoTimeError("The company-scoped Gusto token is unavailable.")
        query = urlencode({
            "entity_type": "Employee", "sort_by": "created_at", "sort_order": "asc",
            "page": page, "per": 25,
        })
        request = Request(f"{self._url}?{query}", headers={
            "Authorization": f"Bearer {token}", "Accept": "application/json",
            "X-Gusto-API-Version": self._api_version,
        })
        try:
            with self._opener.open(request, timeout=self._timeout) as response:
                rows = json.load(response)
                current = int(response.headers["X-Page"])
                pages = int(response.headers["X-Total-Pages"])
                count = int(response.headers["X-Total-Count"])
        except HTTPError as error:
            with error:
                raise GustoTimeError(f"Gusto timesheets returned HTTP {error.code}.") from None
        except (OSError, HTTPException):
            raise GustoTimeError("Could not reach Gusto timesheets.") from None
        except (TypeError, ValueError):
            raise GustoTimeError("Gusto returned invalid timesheet data or pagination.") from None
        if not isinstance(rows, list) or current != page or count < 0 or pages < 0:
            raise GustoTimeError("Gusto returned invalid timesheet data or pagination.")
        return rows, pages, count

    def time_sheets(self):
        records = {}
        expected = None
        for page in range(1, 1001):
            rows, pages, count = self._page(page)
            if expected is None:
                expected = (pages, count)
            if expected != (pages, count) or (page < pages and not rows):
                raise GustoTimeError("Gusto timesheet pages changed during the read.")
            for row in rows:
                try:
                    ref = str(UUID(row["uuid"]))
                    company = str(UUID(row["company_uuid"]))
                except (AttributeError, KeyError, TypeError, ValueError):
                    raise GustoTimeError("Gusto returned an invalid timesheet identity.") from None
                if company != self.company_uuid:
                    raise GustoTimeError("Gusto returned a timesheet outside the authorized company.")
                if ref in records:
                    raise GustoTimeError("Gusto returned duplicate timesheet IDs across pages.")
                records[ref] = row
            if page >= pages:
                if len(records) != count:
                    raise GustoTimeError("Gusto returned an incomplete timesheet collection.")
                return records
        raise GustoTimeError("The Gusto timesheet collection exceeded the read limit.")
