"""EB-17. Local authorization and exact visit bindings for the signed synthetic handoff."""

import re

from .ehr_admission import check, pair_id
from .ehr_transport import channel, config, link_for, require
from .manual_charge import MODE


HELD = "Verify the linked visit and current billing capability before preparing charges."


def enabled(settings):
    cfg = settings.get("ehr_exchange")
    return (settings.get("open_practice_novitas_test") == 1 and settings.get(MODE) == "linked"
            and isinstance(cfg, dict) and isinstance(cfg.get("links"), dict)
            and any(isinstance(link, dict) and link.get("billing_visits") for link in cfg["links"].values()))


def _mappings(links):
    for uid, link in links.items():
        check(isinstance(link, dict))
        visits = link.get("billing_visits", {})
        check(isinstance(visits, dict))
        for ref, item in visits.items():
            check(isinstance(item, dict) and isinstance(ref, str) and re.fullmatch(r"[a-zA-Z0-9-]{1,140}", ref))
            yield uid, ref, item


def requires_session(encounter):
    import frappe

    cfg = frappe.conf.get("ehr_exchange")
    if not isinstance(cfg, dict):
        return False
    links = cfg.get("links", {})
    if not isinstance(links, dict):
        raise ValueError(HELD)
    return any(item.get("appointment_id") for _, ref, item in _mappings(links) if ref == encounter)


def _authorized_config():
    import frappe

    check(enabled(frappe.conf))
    cfg = config("practice")
    require(cfg)
    check("OpenPractice Test Biller" in frappe.get_roles(frappe.session.user))
    return cfg


def _visit(source, day, registry):
    practice, office, patient = registry
    return dict(appointment_id=source, service_date=str(day), practice_id=practice,
                office_id=office, patient_id=patient)


def _route(source, encounter, subscriber, day, registry):
    import frappe

    cfg = _authorized_config()
    if source:
        match = _local_index(cfg).get(source)
        check(match is not None)
        uid, ref, item = match
        expected = _visit(source, day, registry)
    else:
        check(frappe.conf.get("open_practice_novitas_registry") is None and encounter)
        matches = [entry for entry in _mappings(cfg["links"]) if entry[1] == encounter]
        check(len(matches) == 1)
        uid, ref, item = matches[0]
        expected = dict(service_date=str(day))
    check((encounter is None or ref == encounter) and item == expected and link_for(cfg, ref) == uid)
    check(cfg["links"][uid]["subscriber"] == subscriber)
    return cfg, uid, ref


def _local_index(cfg):
    from collections import Counter

    links = cfg["links"]
    refs = {uid: set(link["encounters"]) for uid, link in links.items()}
    owners = Counter(ref for entries in refs.values() for ref in entries)
    mapped = list(_mappings(links))
    appointments = Counter(ref for _, ref, _ in mapped)
    result = {}
    for uid, ref, item in mapped:
        source = item.get("appointment_id")
        if not source:
            continue
        link = links[uid]
        if (source in result or owners[ref] != 1 or appointments[ref] != 1
                or ref not in refs[uid] or link["billing_access"] != "active"):
            result[source] = None
        else:
            result[source] = (uid, ref, item)
    return result


def listed_encounters(rows, subscribers, practice, office, *, include_links=False):
    """One local snapshot for this authorized listing only. Never cache it across actions."""
    import frappe

    try:
        cfg = _authorized_config()
        index = _local_index(cfg)
        selected = {}
        for row in rows:
            source, patient = row["appointment_id"], row["patient_id"]
            if not index.get(source):
                continue
            uid, ref, item = index[source]
            if (cfg["links"][uid]["subscriber"] == subscribers[patient]
                    and item == _visit(source, row["day"], (practice, office, patient))):
                selected[source] = uid, ref
        keys = sorted({uid for uid, _ in selected.values()})
        if not keys:
            return {}
        placeholders = ", ".join(["%s"] * len(keys))
        revoked = {uid for uid, in frappe.db.sql(
            f"SELECT uid FROM ehr_revoked WHERE pair=%s AND uid IN ({placeholders})", (pair_id(cfg), *keys),
        )}
        return {source: (uid, ref) if include_links else ref
                for source, (uid, ref) in selected.items() if uid not in revoked}
    except (ValueError, KeyError, TypeError, AttributeError):
        return {}


def mapped_encounter(source, subscriber, day, registry, *, encounter=None):
    """Local lookup only. Session lists must never request clinical content or capabilities."""
    try:
        cfg, uid, ref = _route(source, encounter, subscriber, day, registry)
        # Read revocations without a remote call or a peer row lock on the listing path.
        channel(cfg, uid, "2.0", dispatching=True).require("read")
        return ref
    except (ValueError, KeyError, TypeError, AttributeError, IndexError):
        raise ValueError(HELD) from None


def capability(source, encounter, subscriber, day):
    """Query the active link, never the presence of diagnoses. Recheck on every save and approval."""
    import frappe
    from .desk_billing import _registry_visit
    from .ehr_site import _billing_peer, _read_projection
    from .site import _registry_link

    try:
        registry = None
        if source:
            visit, current = _registry_visit(source)
            check(current == subscriber and str(visit.day) == str(day))
            registry = visit.registry_practice, visit.registry_office, visit.registry_patient
        cfg, uid, ref = _route(source, encounter, subscriber, day, registry)
        if source:
            practice, patient, role, _ = _registry_link(subscriber, (day,))
            check((practice, role.office, patient) == registry)
        user = frappe.session.user
        current_cfg, current_uid, gate, peer = _billing_peer(ref)
        check((current_cfg, current_uid, peer.subscriber) == (cfg, uid, subscriber))
        if source:
            from .registry.ehr_charge_intake import require_clear

            require_clear(peer, ref)
        # None requests capability.result. A facts.result or failed read cannot authorize manual entry.
        supported = _read_projection(None, cfg, uid, gate, peer)
        check(type(supported) is bool and frappe.session.user == user)
        latest, latest_uid, _ = _route(source, ref, subscriber, day, registry)
        current = channel(latest, latest_uid, peer.version)
        check(current.scope == peer.scope and latest_uid == uid)
        current.require("read")
        peer.require("read")
        gate.current()
        return ref, supported
    except (ValueError, OSError, KeyError, TypeError, AttributeError, IndexError):
        raise ValueError(HELD) from None
