"""Read one explicitly configured registry location through the openHR adapter."""

from dataclasses import dataclass

from open_practice.openhr_adapter import FrappeClient, OpenHRAdapter, OpenHRError

from .practice_binding import CONNECTED, PRACTICE, SETUP


@dataclass(frozen=True)
class CoverageRoute:
    practice: str
    office: str
    location: str
    day: str
    site: str
    company: str
    series: str

    def connected(self, db, *, for_update):
        source = db.get_value(PRACTICE, self.practice, "setup_source", for_update=for_update)
        if not source:
            return False
        setup = db.get_value(
            SETUP, source, ("connection_status", "openhr_site", "openhr_company"),
            as_dict=True, for_update=for_update,
        )
        return bool(setup and setup.connection_status == CONNECTED
                    and (setup.openhr_site, setup.openhr_company) == (self.site, self.company))


def _route(conf, practice, office, location, day):
    # The legacy Desk map is site-wide. Never infer a registry binding from it.
    config = conf["open_practice_registry_openhr"][practice]
    series = config["series"][office][location][day]
    url = config["url"]
    site = config.get("site_name") or url.rstrip("/")
    company = config["company"]
    if not all(isinstance(value, str) and value.strip() == value and value
               for value in (series, company, url, site, config["api_key"], config["api_secret"])):
        raise ValueError("Incomplete openHR configuration.")
    return CoverageRoute(practice, office, location, day, site, company, series), config


def fetch(frappe, practice, office, location, day):
    """No database locks during I/O. Never send booking or patient fields to HR."""
    try:
        route, config = _route(frappe.conf, practice, office, location, day)
        if not route.connected(frappe.db, for_update=False):
            return None
        client = FrappeClient(
            config["url"], config["api_key"], config["api_secret"], site_name=config.get("site_name"),
            timeout=2, total_timeout=6, allow_practicelab_qa=frappe.local.site == "practicelab.opensoft.dev",
        )
        evidence = OpenHRAdapter(client).get_staffing(route.series)
        return route, evidence
    except (OpenHRError, AttributeError, KeyError, TypeError, ValueError, OverflowError):
        return None


def current(frappe, prepared, practice, office, location, day):
    """Discard a response when setup, practice, date or the selected route changed."""
    if prepared is None:
        return None
    prior, evidence = prepared
    try:
        route, _ = _route(frappe.conf, practice, office, location, day)
    except (AttributeError, KeyError, TypeError, ValueError):
        return None
    return evidence if route == prior and route.connected(frappe.db, for_update=True) else None
