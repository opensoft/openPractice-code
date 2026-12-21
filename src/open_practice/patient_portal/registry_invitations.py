"""Registry invitation actions shared by staff search and detail. No HTTP routes."""

from dataclasses import dataclass
import json
from typing import Callable

from ..registry.context import RegistryAccessDenied, RegistryActor
from ..registry.transport import ApiFault, closed_fields, opaque_id
from .identity import Principal
from .workflows import Held, InvitationUnavailable, Portal, digest, require


def invitation_state(api, actor, patient):
    latest = api.sql("SELECT id,state,expires FROM invites WHERE patient=? ORDER BY rowid DESC LIMIT 1",
                     patient).fetchone()
    state = latest["state"] if latest else "none"
    if state in ("sent", "preview", "confirmed") and latest["expires"] <= api.now:
        state = "expired"
    key = latest["id"] if latest else None
    revision = digest(json.dumps([actor, patient, key, state]))
    return key, state, revision


def stop_unavailable_invitation(api, staff, patient, action, revision):
    """Retire only the issuer's displayed attempt. Withhold patient and status data."""
    expected = {"confirm": "preview", "dispatch": "confirmed"}.get(action)
    require(expected)
    api.one("SELECT 1 FROM people p JOIN grants g ON g.practice=p.practice AND g.office=p.office "
            "WHERE p.id=? AND p.practice=? AND p.office=? AND g.actor=? AND g.capability='invite'",
            patient, staff.practice_id, staff.office_id, staff.roster_id)
    key, state, current = invitation_state(api, staff.roster_id, patient)
    require(key and state == expected and revision == current)
    changed = api.sql("UPDATE invites SET state='stopped',secret=NULL "
                      "WHERE id=? AND actor=? AND patient=? AND state=?", key, staff.roster_id, patient, expected)
    require(changed.rowcount == 1)
    # The installed trigger records the stop. Raising here would roll it back.
    return {"available": False}


@dataclass(frozen=True, slots=True)
class InvitationRequest:
    practice: str
    office: str
    patient: str
    action: str
    revision: str | None

    @classmethod
    def parse(cls, payload: dict, practice: str):
        fields = {"practice_id", "patient_id", "office_id", "action"}
        action = payload.get("action")
        if action != "status":
            fields.add("revision")
        closed_fields(payload, fields)
        if (opaque_id(payload["practice_id"]) != practice
                or action not in ("status", "preview", "assist", "confirm", "dispatch", "revoke")):
            raise ApiFault(400, "invalid_request")
        return cls(practice, opaque_id(payload["office_id"]), opaque_id(payload["patient_id"]),
                   action, payload.get("revision"))

    def execute(self, portal: Portal, reader: RegistryActor, authorize: Callable[[], RegistryActor],
                prepared: Callable[[RegistryActor, str, list[str]], None]):
        """Run under the host's practice lock. The registry owns commit and audit anchoring."""
        try:
            require(reader.practice_id == self.practice and reader.office_id == self.office)
            try:
                with portal.command() as api:
                    require(authorize() == reader)
                    try:
                        patient = api.staff(reader.roster_id, self.patient, "invite")
                        require(patient["enabled"])
                    except Held:
                        return stop_unavailable_invitation(api, reader, self.patient, self.action, self.revision)
                    require((patient["practice"], patient["office"]) == (self.practice, self.office))
                    current = invitation_state(api, reader.roster_id, self.patient)
                    masked = None
                    if self.action != "status":
                        masked = self._apply(api, reader.roster_id, current)
                        current = invitation_state(api, reader.roster_id, self.patient)
                    require(authorize() == reader)
                    return self._result(api, reader, prepared, current, masked)
            except InvitationUnavailable:
                # Delivery failure rolled back the prepared response. Report the terminal stop.
                require(authorize() == reader)
                current = invitation_state(api, reader.roster_id, self.patient)
                return self._result(api, reader, prepared, current, None)
        except (Held, RegistryAccessDenied):
            raise ApiFault(404, "not_found") from None

    def _apply(self, api, actor, current):
        key, state, revision = current
        if self.revision != revision:
            raise ApiFault(409, "stale_revision")
        if self.action in ("preview", "assist"):
            _, outcome, label = api.preview(actor, self.patient, assisted=self.action == "assist")
            return label if outcome == "preview" else None
        if self.action in ("confirm", "dispatch"):
            require(key and state == ("preview" if self.action == "confirm" else "confirmed"))
            api.advance(actor, key, dispatch=self.action == "dispatch")
        elif self.action == "revoke":
            api.revoke_invitation(actor, self.patient, key)
        return None

    def _result(self, api, staff, prepared, current, masked):
        _, state, revision = current
        active = state in ("sent", "preview", "confirmed")
        held = state == "stopped" and self.action in ("preview", "confirm", "dispatch")
        permissions = {row["capability"] for row in api.sql(
            "SELECT capability FROM grants WHERE actor=? AND practice=? AND office=?",
            staff.roster_id, self.practice, self.office)}
        confirmed = self.action == "confirm" and state == "confirmed"
        prepared(staff, "invitation", [self.patient])
        return dict(available=True, state=state, revision=revision, masked=masked,
                    confirmed=confirmed, held=held,
                    # A refresh can offer a new attempt without claiming that
                    # a previously sent and later revoked invitation never went out.
                    assist=(held or (state == "stopped" and self.action == "status")) and "assist" in permissions,
                    revoke=active and "revoke" in permissions,
                    replace=active and not masked and not confirmed)


@dataclass(frozen=True, slots=True)
class RegistryInvitationHandler:
    """Handle a registry request under the site's practice lock, without installing a route.

    All callbacks belong to the host. The portal shares the registry transaction.
    Check the sign-in and the human reader again before recording a response or
    allowing the portal to hand off a queued invitation.
    """

    practice: str
    office: str
    principal: Callable[[], Principal]
    read: Callable[[], RegistryActor]
    issuer: Callable[[], RegistryActor]
    open_portal: Callable[[], Portal]
    prepared: Callable[[RegistryActor, str, list[str]], None]
    stop_withdrawn: Callable[[Portal, InvitationRequest, RegistryActor], None]

    def handle(self, payload: dict, practice: str):
        request = InvitationRequest.parse(payload, practice)
        try:
            require((request.practice, request.office) == (self.practice, self.office))
            person = self.principal()
            require(isinstance(person, Principal))
            reader = self.read()
            require((reader.practice_id, reader.office_id) == (self.practice, self.office))
            portal = self.open_portal()

            def current_issuer():
                try:
                    return self.issuer()
                except (RegistryAccessDenied, TimeoutError, ConnectionError):
                    if request.action in ("confirm", "dispatch"):
                        require(self.principal() == person)
                        self.stop_withdrawn(portal, request, reader)
                    raise RegistryAccessDenied() from None

            def prepare(actor, action, subjects):
                require(self.principal() == person and self.read() == reader)
                self.prepared(actor, action, subjects)

            return request.execute(portal, reader, current_issuer, prepare)
        except (Held, RegistryAccessDenied):
            raise ApiFault(404, "not_found") from None


@dataclass(frozen=True, slots=True)
class RegistryVerification:
    """Verify a pending patient in person under the host's practice lock."""

    portal: Portal
    reader: RegistryActor
    authorize_read: Callable[[], RegistryActor]
    prepared: Callable[[RegistryActor, str, list[str]], None]

    def _check(self):
        require(self.authorize_read() == self.reader)
        self.portal.one("SELECT 1 FROM grants WHERE actor=? AND practice=? AND office=? AND capability='verify'",
                        self.reader.roster_id, self.reader.practice_id, self.reader.office_id)

    def execute(self, *, patient=None, ticket=None, in_person=False):
        """The host binds the reader. Neither an invitation grant nor a destination is needed."""
        self._check()
        api = self.portal
        scope = self.reader.practice_id, self.reader.office_id
        if patient is not None:
            require(patient and ticket)
            person = api.patient(patient)
            require((person["practice"], person["office"]) == scope)
            api.activate(self.reader.roster_id, patient, ticket, verified_in_person=in_person)
        # One patient may present the same invitation in multiple sign-in attempts.
        rows = api.sql("SELECT p.id FROM people p WHERE p.practice=? AND p.office=? AND p.active=1 "
                       "AND EXISTS(SELECT 1 FROM invites i JOIN pending t ON t.invite=i.id "
                       "WHERE i.patient=p.id AND i.state='sent' AND i.expires>? AND t.expires>?) ORDER BY p.id",
                       *scope, api.now, api.now).fetchall()
        waiting = [(row["id"], api.patient(row["id"])["display"]) for row in rows]
        self._check()
        if waiting:
            self.prepared(self.reader, "verification", [key for key, _ in waiting])
        return waiting
