"""Bind staff link actions to one site-installed, office-approved EHR adapter."""

import json

from . import ehr_staff
from .ehr_link import LINK_CAPABILITY, LinkRoute
from .transport import ApiFault, opaque_id
from open_practice.ehr_contract import EhrRefusal


def _policy(practice, office):
    import frappe

    policies = frappe.conf.get("registry_ehr_links")
    offices = policies.get(practice) if isinstance(policies, dict) else None
    policy = offices.get(office) if isinstance(offices, dict) else None
    if not isinstance(policy, dict) or set(policy) != {"practice_issuer", "ehr_issuer", "adapter"}:
        raise EhrRefusal()
    # An installed worker can retain the old office grant or peer after an operator change.
    def settings(conf):
        keys = ("registry_ehr_links", "registry_ehr_journal_key", "ehr_exchange")
        return json.dumps([conf.get(key) for key in keys], sort_keys=True, allow_nan=False)

    if settings(frappe.get_site_config()) != settings(frappe.conf):
        raise EhrRefusal()
    return policy


def _binding(practice, office, policy):
    import frappe
    from .ehr_link_store import SiteLinkJournal

    route = LinkRoute(practice, office, policy["practice_issuer"], policy["ehr_issuer"])
    # The real journal constructor checks site, issuers, pin and key separation.
    key = ehr_staff._site_key()
    SiteLinkJournal(route, key=key)
    # Site settings opt into a hook exported by installed code. A browser
    # cannot name a callable, supply credentials or pick a remote address.
    factory = policy["adapter"]
    if (not isinstance(factory, str) or not factory
            or factory not in frappe.get_hooks("openpractice_patient_link_peer", default=[])):
        raise EhrRefusal()
    build_peer = frappe.get_attr(factory)
    if not callable(build_peer):
        raise EhrRefusal()
    return route, build_peer, key


def _authorize(practice, office):
    import frappe
    from .frappe_context import authorize_request

    scope = {"practice_id": practice, "office_id": office}
    reader = authorize_request(capability="patient.read", **scope)
    signer = authorize_request(capability=LINK_CAPABILITY, **scope)
    if (reader.roster_id, reader.party_id) != (signer.roster_id, signer.party_id):
        raise frappe.PermissionError()


def actions(patient):
    """Omit the optional action without preventing ordinary patient reads."""
    if patient.get("active") is not True:
        return []
    try:
        practice, office = patient["practice_id"], patient["office_id"]
        policy = _policy(practice, office)
        _authorize(practice, office)
        route, factory, _ = _binding(practice, office, policy)
        from open_practice.ehr_handoff import peer as native_peer
        if factory is native_peer and not native_peer(route).can_create(patient["patient_id"]):
            return ["ehr_link"]
        return ["ehr_link", "ehr_create"]
    except Exception:
        return []


def available(patient):
    return bool(actions(patient))


def execute(action, payload, practice):
    office = opaque_id(payload.get("office_id"))
    _authorize(practice, office)
    try:
        route, factory, key = _binding(practice, office, _policy(practice, office))
        peer = factory(route)
    except Exception:
        raise ApiFault(503, "temporarily_unavailable") from None
    # PatientLinks validates the closed body and binds tickets to the route
    # and signer. Reconciliation accepts references only, never peer results.
    body = {k: v for k, v in payload.items() if k not in ("practice_id", "office_id")}
    try:
        return action(body, route=route, peer=peer, key=key)
    except (OSError, EhrRefusal):
        raise ApiFault(503, "outcome_indeterminate") from None
