"""Read one explicitly configured registry location through the openHR adapter."""

import json
from dataclasses import dataclass, field
from datetime import date, timedelta
from hashlib import sha256

from open_practice.openhr_adapter import FrappeClient, OpenHRAdapter, OpenHRError

from .practice_binding import CONNECTED, PRACTICE, SETUP


@dataclass(frozen=True)
class CoverageRoute:
    practice: str
    office: str
    location: str
    day: str
    url: str
    site_name: str | None
    company: str
    series: tuple[str, ...]
    includes_previous: bool
    account_fingerprint: bytes = field(repr=False)

    def connected(self, db, source, *, for_update):
        if not source:
            return False
        setup = db.get_value(
            SETUP, source, ("connection_status", "openhr_site", "openhr_company"),
            as_dict=True, for_update=for_update,
        )
        return bool(setup and setup.connection_status == CONNECTED
                    and (setup.openhr_site, setup.openhr_company) == (self.site_name or self.url, self.company))


def _route(conf, practice, office, location, day):
    # The legacy Desk map is site-wide. Never infer a registry binding from it.
    config = conf["open_practice_registry_openhr"][practice]
    days = config["series"][office][location]
    # A Mountain evening may already be the next native work date at the provider.
    selected = date.fromisoformat(day)
    previous, following = ((selected + timedelta(days=offset)).isoformat() for offset in (-1, 1))
    series = (days[day], *(days[key] for key in (previous, following) if key in days))
    if len(set(series)) != len(series):
        raise ValueError("Work dates require distinct series.")
    url = config["url"]
    site_name = config.get("site_name")
    company = config["company"]
    if site_name is not None and (not isinstance(site_name, str) or not site_name.strip()):
        raise ValueError("Invalid site.")
    if not all(isinstance(value, str) and value.strip() == value and value
               for value in (*series, company, url, config["api_key"], config["api_secret"])):
        raise ValueError("Incomplete openHR configuration.")
    # Bind both phases to the same account even if both configuration views refresh.
    account = json.dumps([config["api_key"], config["api_secret"]]).encode()
    return CoverageRoute(
        practice, office, location, day, url.rstrip("/"), site_name, company, series, previous in days,
        sha256(account).digest(),
    ), config


def _verified_route(frappe, practice, office, location, day):
    # Frappe can keep the worker's configuration across requests. Recheck only
    # the selected route and account, without retaining credentials in evidence.
    route, config = _route(frappe.conf, practice, office, location, day)
    try:
        fresh = frappe.get_site_config()
    except Exception as error:
        # Site loading includes deployment-specific hooks. Keep local demand available.
        raise OpenHRError("Unable to verify openHR settings.") from error
    current_route, _ = _route(fresh, practice, office, location, day)
    if route != current_route:
        raise OpenHRError("The openHR route or account has changed.")
    return route, config


def fetch(frappe, practice, office, location, day):
    """No database locks during I/O. Never send booking or patient fields to HR."""
    try:
        route, config = _verified_route(frappe, practice, office, location, day)
        source = frappe.db.get_value(PRACTICE, practice, "setup_source")
        if not route.connected(frappe.db, source, for_update=False):
            return None
        client = FrappeClient(
            config["url"], config["api_key"], config["api_secret"], site_name=config.get("site_name"),
            timeout=2, total_timeout=6, allow_practicelab_qa=frappe.local.site == "practicelab.opensoft.dev",
        )
        adapter = OpenHRAdapter(client)
        evidence = adapter.get_staffing_batch(route.series)
    except (OpenHRError, AttributeError, KeyError, TypeError, ValueError, OverflowError, RecursionError):
        return None
    # Workflow hooks acquire Setup before Practice. Follow their order, but only after the provider I/O.
    if not route.connected(frappe.db, source, for_update=True):
        return None
    return route, source, evidence


def current(frappe, prepared, practice, office, location, day):
    """Discard a response when setup, practice, date or the selected route changed."""
    if prepared is None:
        return None
    prior, source, evidence = prepared
    try:
        route, _ = _verified_route(frappe, practice, office, location, day)
    except (OpenHRError, AttributeError, KeyError, TypeError, ValueError, OverflowError, RecursionError):
        return None
    if route != prior or frappe.db.get_value(PRACTICE, practice, "setup_source", for_update=True) != source:
        return None
    return (evidence, route.includes_previous) if route.connected(frappe.db, source, for_update=True) else None
