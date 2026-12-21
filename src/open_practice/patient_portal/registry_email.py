"""Patient invitation and guest link decisions from the locked registry owner."""

from dataclasses import dataclass
from typing import Callable

from ..registry import privacy
from ..registry.context import RegistryAccessDenied, RegistryGrant, authorize_registry_action
from ..registry.patients import PatientNotFound
from ..registry.transport import ApiFault
from .workflows import ContactRestricted, Held, opaque


_GUEST_CHANNELS = {"visit": "email", "payment": "text_message"}


@dataclass(frozen=True)
class RegistryContacts:
    """Use server-supplied session and owner readers inside the caller's practice lock.

    The isolated portal hands off synchronously. A live sender would need a
    transactional outbox and a fresh decision when it accepts the message.
    """

    session_user: str
    current_grant: Callable[[], RegistryGrant | None]
    get_patient: Callable[[str, str], dict]
    practice_day: Callable[[str], str]
    tokens: object

    def _staff(self, staff, person):
        actor = authorize_registry_action(
            self.session_user, self.current_grant(), practice_id=person["practice"],
            capability=privacy.RESOLVE_CAPABILITY, office_id=person["office"],
        )
        if actor.roster_id != staff:
            raise RegistryAccessDenied()
        return actor

    def _patient(self, person):
        patient = self.get_patient(person["practice"], person["id"])
        if (not patient or patient["practice_id"] != person["practice"]
                or patient["office_id"] != person["office"]
                or patient["patient_id"] != person["id"] or not patient["active"]):
            raise PatientNotFound()
        return patient

    def __call__(self, staff, person, attempt):
        try:
            actor = self._staff(staff, person)
            return privacy.resolve_invitation_email(
                self._patient(person), actor, contact_ref=attempt, day=self.practice_day(person["practice"]),
                request_id=opaque(), tokens=self.tokens,
            )
        except (ApiFault, PatientNotFound, RegistryAccessDenied, TimeoutError, ConnectionError):
            return None

    def invitation_binding(self, person, issuer, ref):
        try:
            return privacy.invitation_binding(
                self._patient(person), issuer=issuer, contact_ref=ref,
                day=self.practice_day(person["practice"]), tokens=self.tokens,
            )
        except PatientNotFound:
            return None
        except (ApiFault, RegistryAccessDenied, TimeoutError, ConnectionError):
            raise Held() from None

    def issue_guest(self, staff, person, purpose, ref):
        channel = _GUEST_CHANNELS[purpose]
        try:
            actor = self._staff(staff, person)
            patient = self._patient(person)
            day = self.practice_day(person["practice"])
            decision = privacy.resolve(
                patient, actor, role="patient", channel=channel, contact_ref=ref,
                day=day, request_id=opaque(), tokens=self.tokens,
            )
            if decision["status"] != "permitted" or decision["channel"] != channel:
                raise ContactRestricted()
            destination = decision["destination"]
            binding = privacy.guest_contact_binding(
                patient, channel=channel, contact_ref=ref, day=day,
                tokens=self.tokens, expected=destination,
            )
            if not binding:
                raise ContactRestricted()
            return destination["address" if channel == "email" else "number"], binding
        except PatientNotFound:
            raise ContactRestricted() from None
        except (ApiFault, RegistryAccessDenied, TimeoutError, ConnectionError):
            return None

    def guest_binding(self, person, purpose, ref):
        # Only the validated link supplies the subject and purpose. This read has
        # no staff session and must not create delivery work or return an address.
        try:
            return privacy.guest_contact_binding(
                self._patient(person), channel=_GUEST_CHANNELS[purpose], contact_ref=ref,
                day=self.practice_day(person["practice"]), tokens=self.tokens,
            )
        except PatientNotFound:
            return None
        except (ApiFault, RegistryAccessDenied, TimeoutError, ConnectionError):
            # An unavailable owner blocks this request without proving a change.
            raise Held() from None


# Keep the existing invitation adapter import for callers of the earlier fixture.
RegistryEmail = RegistryContacts
