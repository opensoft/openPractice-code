"""Colorado synthetic billing. Check the saved visit before freezing a claim batch."""

from datetime import date
from hashlib import sha256
from pathlib import Path
import re

from open_practice.frozen_837p import load_frozen_json
from open_practice.mock_openchart import REGISTRY_FLU_PREFIX


HOLD = "Hold this batch until the booked clinician and rendering identity are verified for each service."
_PIN = "open_practice_novitas_renderers_sha256"
_FILE = "openpractice-novitas-synthetic-renderers.json"
_SCOPE = ("practice_id", "office_id", "location_id", "provider_id", "payer_id", "payer_filing",
          "payer_product", "billing_npi", "billing_tax_qualifier", "billing_tax_id")
_FIELDS = {*_SCOPE, "first_day", "last_day", "rendering_first_name", "rendering_last_name",
           "rendering_npi", "rendering_taxonomy"}


def _require(ok):
    if not ok:
        raise ValueError(HOLD)


def _day(value):
    day = date.fromisoformat(str(value))
    _require(day.isoformat() == str(value))
    return day


def _load_rules(site):
    # Only the independent, site-private synthetic fixture is supported. Re-read
    # its pin on each submission so a worker cache cannot extend an old decision.
    _require(site.conf.get("open_practice_novitas_test") == 1)
    _require(site.conf.get("open_practice_novitas_roster_mode") == "approved-synthetic")
    config = Path(site.get_site_path("site_config.json"))
    pin = load_frozen_json(config.read_text(encoding="utf-8"))[_PIN]
    path = Path(site.get_site_path("private", _FILE))
    with path.open("rb") as stream:
        raw = stream.read(2_000_001)
    _require(len(raw) <= 2_000_000 and sha256(raw).hexdigest() == pin)
    document = load_frozen_json(raw.decode("utf-8-sig"))
    _require(isinstance(document, dict) and document.keys() == {"schema", "synthetic", "rules"})
    _require(document["synthetic"] is True and document["schema"] == "openpractice.synthetic-renderers.v2")
    rules = document["rules"]
    _require(isinstance(rules, list) and 1 <= len(rules) <= 1000)
    index = {}
    for rule in rules:
        _require(isinstance(rule, dict) and rule.keys() == _FIELDS)
        for key, value in rule.items():
            _require(isinstance(value, str) and value.strip() == value and len(value) <= 160
                     and (value or key == "rendering_taxonomy"))
        _require(all(re.fullmatch(r"[A-Za-z0-9_.:-]{1,140}", rule[key]) for key in _SCOPE[:4]))
        _require(re.fullmatch(r"[0-9]{9}", rule["billing_tax_id"]))
        _require(all(re.fullmatch(r"[0-9]{10}", rule[key]) for key in ("rendering_npi", "billing_npi")))
        first, last = _day(rule["first_day"]), _day(rule["last_day"])
        _require(first <= last)
        renderer = {"first": rule["rendering_first_name"].upper(),
                    "last": rule["rendering_last_name"].upper(), "npi": rule["rendering_npi"]}
        if rule["rendering_taxonomy"]:
            renderer["taxonomy"] = rule["rendering_taxonomy"].upper()
        index.setdefault(tuple(rule[key] for key in _SCOPE), []).append((first, last, renderer))
    return index


def _service(site, case, identity):
    from open_practice.desk_billing import DESK_APPOINTMENT
    from open_practice.site import registry_binding_fingerprint

    source = case["source_appointment"]
    _require(isinstance(source, str) and source)
    visit = site.db.get_value(
        DESK_APPOINTMENT, source,
        ["name", "registry_practice", "registry_office", "registry_patient", "registry_provider",
         "location", "day", "stage"], as_dict=True, for_update=True,
    )
    _require(visit and visit.name == source and visit.stage == "wrapped")
    practice, office = visit.registry_practice, visit.registry_office
    _require(practice and office and visit.registry_patient and visit.location and visit.registry_provider)
    _require((practice, office) == (identity["practice_id"], identity["office_id"]))
    binding = registry_binding_fingerprint(practice, visit.registry_patient)
    _require(binding == identity["binding_sha256"] == case["registry_binding_sha256"])
    _require(_day(visit.day) == _day(case["service_date"]))
    # A later withdrawal of scheduling privileges does not reassign a historical visit.
    roster = site.db.get_value("Registry Roster Binding", visit.registry_provider,
                               ["name", "practice"], as_dict=True, for_update=True)
    _require(roster and roster.name == visit.registry_provider and roster.practice == practice)
    return (practice, office, visit.location, visit.registry_provider), _day(visit.day)


def require_booked_renderers(site, data, cases, identities):
    """Check registry bookings in the existing release transaction. Never alter frozen evidence."""
    try:
        linked = [case for case in cases if case.get("registry_binding_sha256")
                  or re.fullmatch(r"visit-[0-9a-f]{64}", case.get("source_appointment") or "")
                  or (case.get("chart_encounter_ref") or "").startswith(REGISTRY_FLU_PREFIX)]
        if not linked:
            return  # Standalone PracticeLab exercises have no registry clinician.
        _require(len(linked) == len(cases))
        index = _load_rules(site)
        rows = {row["claim"]["id"]: row for row in data["claims"]}
        _require(len(rows) == len(data["claims"]) == len(cases))
        _require(set(rows) == {case["name"] for case in cases})
        entity = data["billing_provider"]
        _require(entity["entity_type"] == "2" and entity["tax_qualifier"] == "EI")
        for case in linked:
            scope, day = _service(site, case, identities[case["subscriber_ref"]])
            row = rows[case["name"]]
            payer = row["payer"]
            product = (payer["id"], payer["filing"], payer["name"])
            _require(product == ("04112", "MB", "MEDICARE PART B"))
            key = (*scope, *product, entity["npi"], entity["tax_qualifier"], entity["tax_id"])
            matches = [person for first, last, person in index.get(key, ()) if first <= day <= last]
            _require(len(matches) == 1 and matches[0] == row["claim"]["rendering_provider"])
    except (OSError, AttributeError, ValueError, TypeError, KeyError, IndexError):
        raise ValueError(HOLD) from None
