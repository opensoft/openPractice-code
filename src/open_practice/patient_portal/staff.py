"""Opt-in staff invitation endpoint shared by registry search and patient detail."""

from dataclasses import dataclass
import os
from typing import Callable

import frappe

from open_practice.registry import audit, privacy
from open_practice.registry.api import v1
from open_practice.registry.context import RegistryActor
from open_practice.registry.frappe_context import resolve_staff_actor

from .frappe_site import site_binding
from .identity import Principal
from .registry_invitations import InvitationRequest, RegistryInvitationHandler, stop_unavailable_invitation
from .workflows import Portal, require


@dataclass(frozen=True, slots=True)
class StaffInvitations:
    """The deployment supplies the scope, signed-in person and participating portal transaction."""

    origin: str
    practice: str
    office: str
    principal: Callable[[], Principal]
    open_portal: Callable[[], Portal]

    def _reader(self):
        return v1.authorize_request(
            practice_id=self.practice, office_id=self.office, capability="patient.read", for_update=True,
        )

    def _issuer(self):
        return resolve_staff_actor(
            frappe.session.user, practice_id=self.practice, office_id=self.office,
            capability=privacy.RESOLVE_CAPABILITY, for_update=True,
        )

    def _prepared(self, actor: RegistryActor, action: str, subjects: list[str]):
        audit.record_portal_response(
            actor, practice_id=self.practice, office_id=self.office, action=action, subjects=subjects,
        )

    def _stop_withdrawn(self, api: Portal, request: InvitationRequest, reader: RegistryActor):
        # Communication permission changed. Retire only this reader's displayed
        # attempt, without disclosing any invitation or patient information.
        current = resolve_staff_actor(
            frappe.session.user, practice_id=self.practice, office_id=self.office,
            capability="patient.read", for_update=True,
        )
        require(current == reader)
        api.staff(current.roster_id, request.patient, "invite")
        stop_unavailable_invitation(api, current, request.patient, request.action, request.revision)
        # The stopped attempt and audit trigger must survive the denied response.
        audit.commit_and_anchor(self.practice)

    def handle(self, payload, practice, request_id):
        """Run inside the registry API's staff session, office preflight and practice lock."""
        return RegistryInvitationHandler(
            practice=self.practice, office=self.office, principal=self.principal, read=self._reader,
            issuer=self._issuer, open_portal=self.open_portal, prepared=self._prepared,
            stop_withdrawn=self._stop_withdrawn,
        ).handle(payload, practice)


if os.environ.get("OPEN_PRACTICE_PORTAL_INVITATIONS") == "1":
    @frappe.whitelist(methods=["POST"])
    def invitation_v1(request=None):
        binding = site_binding("open_practice_portal_invitations").invitation_controller()
        if ("https://" + frappe.request.host != binding.origin
                or frappe.request.headers.get("Origin") != binding.origin):
            raise frappe.PermissionError
        # The registry transport parses the original JSON and checks the named
        # user's session and CSRF token before opening the practice transaction.
        return v1._response(binding.handle, "patient.read", office_required=True)
