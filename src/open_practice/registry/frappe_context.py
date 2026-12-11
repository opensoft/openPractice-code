"""Resolve the registry's scoped staff grant from trusted Frappe state."""

import frappe

from .context import RegistryAccessDenied, RegistryActor, RegistryGrant, authorize_registry_action


DENIED = "Registry access denied."


def resolve_staff_actor(
    session_user_id: str | None,
    *,
    practice_id: str,
    capability: str,
    office_id: str | None = None,
    for_update: bool = False,
) -> RegistryActor:
    """Resolve current practice, office, roster and grant from the site's database.

    HTTP callers use authorize_request. Internal callers must already have a
    trusted session identity. Protected writers recheck the grant under their
    transaction guard.
    """
    if (
        not session_user_id
        or session_user_id.casefold() in {"guest", "administrator"}
        or not isinstance(practice_id, str)
        or not practice_id
        or not isinstance(capability, str)
        or not capability
        or (office_id is not None and (not isinstance(office_id, str) or not office_id))
    ):
        raise RegistryAccessDenied(DENIED)

    if frappe.db.get_value("Registry Practice", practice_id, "active", for_update=for_update) != 1:
        raise RegistryAccessDenied(DENIED)
    if office_id is not None and not frappe.db.get_value(
        "Registry Office", {"name": office_id, "practice": practice_id, "active": 1}, "name", for_update=for_update
    ):
        raise RegistryAccessDenied(DENIED)

    binding_filters = {"user": session_user_id, "practice": practice_id, "active": 1}
    binding_fields = ["name", "party_id", "actor_kind"]
    if for_update:
        bindings = frappe.db.get_values(
            "Registry Roster Binding", binding_filters, binding_fields,
            as_dict=True, limit=2, for_update=True,
        )
    else:
        bindings = frappe.get_all(
            "Registry Roster Binding", filters=binding_filters,
            fields=binding_fields, limit_page_length=2,
        )
    if len(bindings) != 1 or bindings[0].get("actor_kind") != "human":
        raise RegistryAccessDenied(DENIED)

    binding = bindings[0]
    grant_filters = {"roster_binding": binding["name"], "capability": capability, "active": 1}
    if for_update:
        grants = frappe.db.get_values(
            "Registry Staff Grant", grant_filters, ["role", "office"],
            as_dict=True, order_by="name asc", for_update=True,
        )
    else:
        grants = frappe.get_all(
            "Registry Staff Grant", filters=grant_filters,
            fields=["role", "office"], order_by="name asc",
        )
    for record in grants:
        office = record["office"]
        grant = RegistryGrant(
            user_id=session_user_id,
            roster_id=binding["name"],
            party_id=binding["party_id"],
            practice_id=practice_id,
            role=record["role"],
            actor_kind=binding["actor_kind"],
            capabilities=frozenset({capability}),
            office_ids=frozenset({office}) if office else None,
            active=True,
        )
        try:
            return authorize_registry_action(
                session_user_id, grant, practice_id=practice_id, capability=capability, office_id=office_id
            )
        except RegistryAccessDenied:
            continue
    raise RegistryAccessDenied(DENIED)


def require_staff_session() -> str:
    """Check the browser transport before reading or locking tenant data."""
    request = getattr(frappe.local, "request", None)
    session = frappe.session
    user = getattr(session, "user", None)
    session_id = getattr(session, "sid", None)
    csrf_token = getattr(getattr(session, "data", None), "csrf_token", None)
    if (
        not user
        or user.casefold() in {"guest", "administrator"}
        or request is None
        or request.method != "POST"
        or "Authorization" in request.headers
        or not session_id
        or request.cookies.get("sid") != session_id
        or not csrf_token
        or request.headers.get("X-Frappe-CSRF-Token") != csrf_token
    ):
        frappe.flags.disable_traceback = True
        raise frappe.PermissionError(DENIED)
    return user


def authorize_request(
    *, practice_id: str, capability: str, office_id: str | None = None, for_update: bool = False
) -> RegistryActor:
    """Resolve the current grant for a named staff member's browser request."""
    user = require_staff_session()
    try:
        return resolve_staff_actor(
            user, practice_id=practice_id, capability=capability,
            office_id=office_id, for_update=for_update,
        )
    except RegistryAccessDenied:
        frappe.flags.disable_traceback = True
        raise frappe.PermissionError(DENIED) from None
