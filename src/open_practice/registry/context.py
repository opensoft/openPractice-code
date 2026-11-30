"""Access policy for a server-resolved registry session and active grant."""

from dataclasses import dataclass


class RegistryAccessDenied(PermissionError):
    """Uniform denial for missing or insufficient staff authority."""


@dataclass(frozen=True, slots=True)
class RegistryGrant:
    """Current grant projected from trusted roster and permission records."""

    user_id: str
    roster_id: str
    party_id: str
    practice_id: str
    role: str
    actor_kind: str
    capabilities: frozenset[str]
    office_ids: frozenset[str] | None
    active: bool


@dataclass(frozen=True, slots=True)
class RegistryActor:
    """Named human and acting scope to use for policy and audit."""

    roster_id: str
    party_id: str
    role: str
    practice_id: str
    office_id: str | None


def authorize_registry_action(
    session_user_id: str | None,
    grant: RegistryGrant | None,
    *,
    practice_id: str,
    capability: str,
    office_id: str | None = None,
) -> RegistryActor:
    """Resolve one human grant for a given action and authorized target scope.

    The caller obtains the session identity and grant from trusted server state,
    verifies the office belongs to the practice, and supplies the capability
    required by the operation. Resolve current state again before protected
    disclosure or commit. This function is internal and has no HTTP entry point.
    """
    if not session_user_id or session_user_id.casefold() in {"guest", "administrator"}:
        raise RegistryAccessDenied("Registry access denied.")

    if (
        grant is None
        or grant.active is not True
        or grant.actor_kind != "human"
        or grant.user_id != session_user_id
        or not grant.roster_id
        or not grant.party_id
        or not grant.role
        or not practice_id
        or grant.practice_id != practice_id
        or not capability
        or capability not in grant.capabilities
    ):
        raise RegistryAccessDenied("Registry access denied.")

    if grant.office_ids is not None and (office_id is None or office_id not in grant.office_ids):
        raise RegistryAccessDenied("Registry access denied.")

    return RegistryActor(
        roster_id=grant.roster_id,
        party_id=grant.party_id,
        role=grant.role,
        practice_id=practice_id,
        office_id=office_id,
    )
