"""Project dated registry facts into the encrypted outbox. No network calls.

An operator opts in each office via the site's registry_ehr_calendar_owners
mapping {practice_id: {office_id: roster_binding}}. That binding owns blocked
work. The scheduled integration has its own opaque attribution. No browser
parameters, wall-clock overrides or patient identifiers are accepted.
"""

from datetime import datetime, timedelta
from time import time

from open_practice.ehr_transport import config
from . import fact_commands
from .ehr_link import LinkRoute
from .ehr_link_store import SiteLinkJournal, _check
from .ehr_publication import _project
from .ehr_staff import _bound_patient, _clean, _publish, _restore_fields, _site_key, _version, registry_transaction
from .tokens import RegistryTokens


def _next_day(local):
    # Local midnight, not a fixed 24 hours across daylight saving changes.
    return int(datetime.combine(local.date() + timedelta(days=1), datetime.min.time(), local.tzinfo).timestamp())


def _routes(owners):
    cfg = config("practice")
    key = _site_key()
    routes = {}
    _check(isinstance(owners, dict))
    for practice, offices in owners.items():
        _check(isinstance(offices, dict) and offices)
        for office, owner in offices.items():
            _check(all(isinstance(x, str) and x and x.strip() == x for x in (practice, office, owner)))
            route = LinkRoute(practice, office, cfg["practice"], cfg["chart"])
            journal = SiteLinkJournal(route, key=key)
            routes[journal.route_key()] = journal, owner
    return routes


def _adopt(journal, now):
    """Index a bounded page of older approvals using authenticated route metadata."""
    failed = 0
    with journal.transaction():
        journal.check_key()
        journal.cursor.execute(
            "SELECT i.link_id,l.evidence FROM ehr_registry_link_index i "
            "JOIN ehr_patient_link l ON l.link_id=i.link_id "
            "LEFT JOIN ehr_revoked r ON r.pair=%s AND r.uid=i.link_id "
            "WHERE i.calendar_route IS NULL AND i.calendar_due<=%s AND l.pair=%s "
            "AND l.state IN ('active','identity_review') AND r.uid IS NULL "
            "ORDER BY i.calendar_due,i.link_id LIMIT 64", (journal.channel, now, journal.pair))
        for uid, evidence in journal.cursor.fetchall():
            try:
                row = journal._decode(evidence)
                _check(row["site"] == journal.site and row["channel"] == journal.channel and row["link_id"] == uid)
                key = journal._index("route", row["route"])
            except (ValueError, KeyError, TypeError):
                journal.cursor.execute(
                    "UPDATE ehr_registry_link_index SET calendar_due=%s WHERE link_id=%s AND calendar_route IS NULL",
                    (now + 300, uid))
                failed += 1
            else:
                journal.cursor.execute(
                    "UPDATE ehr_registry_link_index SET calendar_route=%s WHERE link_id=%s AND calendar_route IS NULL",
                    (key, uid))
    return failed


def _due(journal, now, routes):
    placeholders = ",".join(["%s"] * len(routes))
    with journal.transaction():
        journal.cursor.execute(
            "SELECT i.link_id,i.calendar_route,l.evidence FROM ehr_registry_link_index i "
            "JOIN ehr_patient_link l ON l.link_id=i.link_id "
            "LEFT JOIN ehr_revoked r ON r.pair=%s AND r.uid=i.link_id "
            f"WHERE i.calendar_route IN ({placeholders}) AND i.calendar_due<=%s AND l.pair=%s "
            "AND l.state IN ('active','identity_review') AND r.uid IS NULL "
            "ORDER BY i.calendar_due,i.link_id LIMIT 64",
            (journal.channel, *routes, now, journal.pair))
        return journal.cursor.fetchall()


def _defer(journal, uid, now):
    # A disabled office or a bad binding cannot starve later links. Avoid
    # overwriting a concurrent worker's committed next check.
    with journal.transaction():
        journal.cursor.execute(
            "UPDATE ehr_registry_link_index SET calendar_due=%s WHERE link_id=%s AND calendar_due<=%s",
            (now + 300, uid, now))


def _require_office(db, route, owner):
    from .frappe_context import resolve_staff_actor

    user = db.get_value("Registry Roster Binding", owner, "user", for_update=True)
    _check(user and db.get_value("User", user, "enabled", for_update=True) == 1)
    reader = resolve_staff_actor(user, practice_id=route.practice_id, office_id=route.office_id,
                                 capability="patient.read", for_update=True)
    _check(reader.roster_id == owner)


def _publish_version(journal, row, snapshot, version, owner):
    if row["state"] == "identity_review":
        return "held"
    # A preview can observe and version today's projection before this
    # pass. Decide from the link's publications, not the patient ordinal alone.
    journal.cursor.execute(
        "SELECT ordinal,state,cause FROM ehr_patient_link_outbox WHERE link_id=%s AND state<>'resolved' "
        "ORDER BY ordinal DESC LIMIT 1 FOR UPDATE",
        (row["link_id"],))
    prior = journal.cursor.fetchone()
    last = max(row["version"], row.get("confirmed", {}).get("version", 0),
               prior[0] if prior else 0)
    _check(version >= last)
    retry = prior and prior[1:] == ("blocked", "baseline")
    if version == last and not retry:
        return "unchanged"
    return _publish(journal, row, snapshot, version, owner, False,
                    integration=journal._index("calendar", journal.route_key()))


def _advance(journal, owner, uid, patient_id, now):
    import frappe

    with registry_transaction(journal.route, patient_id, owner) as (binding, patient):
        # Staff confirmations lock grants and User before the common issuer
        # pair. Keep that order even when the user spans practices.
        _require_office(frappe.db, journal.route, owner)
        with journal.enlisted(frappe.db._cursor):
            return _advance_locked(journal, owner, uid, binding, patient, now)


def _advance_locked(journal, owner, uid, binding, patient, now):
    import frappe
    from . import audit

    patient_id = patient["patient_id"]
    journal.cursor.execute(
        "SELECT patient_key,calendar_due FROM ehr_registry_link_index "
        "WHERE link_id=%s AND calendar_route=%s FOR UPDATE", (uid, journal.route_key()))
    index = journal.cursor.fetchone()
    _check(index and index[0] == binding)
    if index[1] > now:
        return "unchanged"
    row = journal.entry(uid)
    _check(row and row["patient"] == patient_id)
    if row["state"] not in ("active", "identity_review"):
        return "inactive"
    local = fact_commands.practice_local_time(journal.route.practice_id)
    # The registry may have read yesterday's activity before waiting for
    # the pair lock. Re-read it if the pass crossed local midnight.
    if datetime.fromtimestamp(now, local.tzinfo).date() != local.date():
        patient = _bound_patient(journal.route, patient_id)
    snapshot = _project(patient, local.date().isoformat())
    if "field_keys" not in row:
        _restore_fields(journal, row, patient, snapshot)
        if "field_keys" not in row:
            yesterday = (local.date() - timedelta(days=1)).isoformat()
            _restore_fields(journal, row, patient, _project(patient, yesterday))
    version = _version(frappe.db, RegistryTokens(audit._master_key()), patient, snapshot)
    result = _publish_version(journal, row, snapshot, version, owner)
    journal.cursor.execute(
        "UPDATE ehr_registry_link_index SET calendar_due=%s WHERE link_id=%s", (_next_day(local), uid))
    return result


def publish_due():
    """Frappe cron entry. One short independent transaction per due link."""
    import frappe
    from .recovery import require_serving

    owners = frappe.conf.get("registry_ehr_calendar_owners")
    if not owners:
        return {}
    _clean(frappe.db)
    require_serving()
    routes = _routes(owners)
    # All journals for this site use the same authenticated issuer pair
    # and envelope key. Selection is a hint. _advance reopens the locked row.
    reader, _ = next(iter(routes.values()))
    now = int(time())
    counts = {}
    failed = _adopt(reader, now)
    for uid, route_key, evidence in _due(reader, now, routes):
        try:
            journal, owner = routes[route_key]
            candidate = journal._decode(evidence)
            _check(candidate["link_id"] == uid and journal._index("route", candidate["route"]) == route_key)
            result = _advance(journal, owner, uid, candidate["patient"], now)
        except Exception:
            # Keep registry data and driver errors out of scheduler logs.
            _defer(reader, uid, now)
            result = "failed"
        counts[result] = counts.get(result, 0) + 1
    if failed or counts.get("failed"):
        raise RuntimeError("Scheduled registry publication failed. Deferred links will retry.")
    return counts
