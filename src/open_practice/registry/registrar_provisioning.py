"""Provision office-scoped registrar access through a trusted offline operator."""

import frappe

from . import audit, lifecycle, same_person
from .context import RegistryAccessDenied, RegistryActor
from .practice_binding import OFFICE, PRACTICE
from .protective_effects import GRANT, ROSTER, _reference


_ACTION = "provision_registrar"
_REASON = "explicit_registrar_approval"
_ROLE = "registrar"
_OPERATOR = "site_operator"
_DENIED = "An approved offline registrar grant for this practice is required."


def _named_human(practice, roster):
    binding = frappe.db.get_value(
        ROSTER, {"name": roster, "practice": practice, "active": 1, "actor_kind": "human"},
        ["user", "party_id"], as_dict=True, for_update=True,
    )
    if (not binding or not binding.party_id or not binding.user
            or binding.user.casefold() in {"guest", "administrator"}
            or frappe.db.get_value("User", binding.user, "enabled", for_update=True) != 1):
        raise RegistryAccessDenied(_DENIED)
    active = frappe.db.get_values(
        ROSTER, {"practice": practice, "user": binding.user, "active": 1}, "name",
        limit=2, for_update=True,
    )
    if len(active) != 1:
        raise RegistryAccessDenied(_DENIED)
    return binding


def _replay(event, operator, registrar, office, recipe):
    subjects = event["subjects"]
    if (event["actor_id"] != operator or event["office_id"] != office
            or event["source"] != _OPERATOR or event["reason_code"] != _REASON
            or len(subjects) != len(recipe) + 1 or subjects[0] != registrar):
        raise RegistryAccessDenied(_DENIED)

    grant_ids = dict(zip(recipe, subjects[1:], strict=True))
    for capability, grant_id in grant_ids.items():
        grant = frappe.db.get_value(
            GRANT, grant_id, ["roster_binding", "role", "capability", "office", "active"],
            as_dict=True, for_update=True,
        )
        if (not grant or grant.roster_binding != registrar or grant.role != _ROLE
                or grant.capability != capability or (grant.office or None) != recipe[capability]
                or grant.active != 1):
            raise RegistryAccessDenied(_DENIED)
    return {"event_id": event["event_id"], "grant_ids": grant_ids}


def provision_registrar(practice_id, registrar_roster, *, operator_roster, approval_ref):
    """Apply a practice-approved grant for an already enrolled, named registrar."""
    from .recovery import is_serving

    if (not all(_reference(ref) for ref in (practice_id, registrar_roster, operator_roster, approval_ref))
            or getattr(frappe.local, "request", None) is not None
            or getattr(frappe.local, "job", None) is not None
            or not is_serving()):
        raise RegistryAccessDenied(_DENIED)

    try:
        scope = frappe.db.get_value(
            PRACTICE, {"name": practice_id, "active": 1},
            ["setup_source", "primary_office"], as_dict=True, for_update=True,
        )
        if (not scope or not scope.setup_source or not scope.primary_office or not frappe.db.get_value(
            OFFICE, {"name": scope.primary_office, "practice": practice_id, "active": 1},
            "name", for_update=True,
        )):
            raise RegistryAccessDenied(_DENIED)
        office = scope.primary_office
        operator = _named_human(practice_id, operator_roster)
        registrar = _named_human(practice_id, registrar_roster)
        if (operator.user == registrar.user
                or operator.party_id in same_person.protected_members(practice_id, registrar.party_id)):
            raise RegistryAccessDenied(_DENIED)

        recipe = {
            "patient.search": None,
            "patient.register": office,
            "patient.read": office,
            "patient.update": office,
            lifecycle.CAPABILITY: office,
        }
        request_id = audit._digest(audit._master_key(), "registry-registrar-approval", [practice_id, approval_ref])
        _, events = audit._read_chain(practice_id, audit._GENESIS)
        saved = next((event for event in events if event["action"] == _ACTION
                      and event["request_id"] == request_id), None)
        if saved:
            receipt = _replay(saved, operator_roster, registrar_roster, office, recipe)
        else:
            existing = frappe.db.get_values(
                GRANT, {"roster_binding": registrar_roster, "role": _ROLE, "active": 1,
                        "capability": ["in", list(recipe)]},
                ["capability", "office"], for_update=True,
            )
            if any((grant_office or None) == recipe[capability] for capability, grant_office in existing):
                raise RegistryAccessDenied(_DENIED)
            grant_ids = {
                capability: frappe.get_doc({
                    "doctype": GRANT, "roster_binding": registrar_roster, "role": _ROLE,
                    "capability": capability, "office": grant_office, "active": 1,
                }).insert(ignore_permissions=True).name
                for capability, grant_office in recipe.items()
            }
            actor = RegistryActor(operator_roster, operator.party_id, _OPERATOR, practice_id, office)
            event_id = audit._append_event(
                actor, _ACTION, request_id, [registrar_roster, *grant_ids.values()], _REASON, {}, source=_OPERATOR,
            )
            receipt = {"event_id": event_id, "grant_ids": grant_ids}
        audit.commit_and_anchor(practice_id)
    except Exception:
        frappe.db.rollback()
        raise
    return receipt
