"""EB-17. Local authorization and exact visit bindings for the signed synthetic handoff."""

import re

from .ehr_admission import check
from .ehr_transport import channel, config, link_for, require
from .manual_charge import MODE


HELD = "Verify the linked visit and current billing capability before preparing charges."


def enabled(settings):
    cfg = settings.get("ehr_exchange")
    return (settings.get("open_practice_novitas_test") == 1 and settings.get(MODE) == "linked"
            and isinstance(cfg, dict) and isinstance(cfg.get("links"), dict)
            and any(isinstance(link, dict) and link.get("billing_visits") for link in cfg["links"].values()))


def requires_session(encounter):
    import frappe

    cfg = frappe.conf.get("ehr_exchange")
    if not isinstance(cfg, dict):
        return False
    return any(link.get("billing_visits", {}).get(encounter, {}).get("appointment_id")
               for link in cfg.get("links", {}).values())


def _route(source, encounter, subscriber, day, registry):
    import frappe

    check(enabled(frappe.conf))
    cfg = config("practice")
    require(cfg)
    check("OpenPractice Test Biller" in frappe.get_roles(frappe.session.user))
    if source:
        expected = dict(appointment_id=source, service_date=str(day), practice_id=registry[0],
                        office_id=registry[1], patient_id=registry[2])
    else:
        check(frappe.conf.get("open_practice_novitas_registry") is None and encounter)
        expected = dict(service_date=str(day))
    matches = []
    for uid, link in cfg["links"].items():
        for ref, item in link.get("billing_visits", {}).items():
            if (source and item.get("appointment_id") == source) or (encounter and ref == encounter):
                matches.append((uid, ref, item))
    check(len(matches) == 1)
    uid, ref, item = matches[0]
    check(isinstance(ref, str) and re.fullmatch(r"[a-zA-Z0-9-]{1,140}", ref))
    check((encounter is None or ref == encounter) and item == expected and link_for(cfg, ref) == uid)
    check(cfg["links"][uid]["subscriber"] == subscriber)
    return cfg, uid, ref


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
        # None requests capability.result. A facts.result or failed read cannot authorize manual entry.
        supported = _read_projection(None, cfg, uid, gate, peer)
        check(type(supported) is bool and frappe.session.user == user)
        check(_route(source, ref, subscriber, day, registry) == (cfg, uid, ref))
        peer.require("read")
        gate.current()
        return ref, supported
    except (ValueError, OSError, KeyError, TypeError, AttributeError, IndexError):
        raise ValueError(HELD) from None
