"""Practice-local Party roles and simulated openCRM decisions (owner ruling 32).

Trusted adapters supply verified opaque references. No connector, payload,
financial account, portal grant or clinical record is created here.
"""

from dataclasses import dataclass
from datetime import datetime, timezone
from threading import RLock
from typing import Callable

from .accounts import _instant, _references


@dataclass(frozen=True, slots=True)
class _Registration:
    guarantor: str
    authority: str
    at: datetime


@dataclass(frozen=True, slots=True)
class _Lead:
    stage: str
    authority: str
    at: datetime


@dataclass(frozen=True, slots=True)
class _Service:
    authority: str
    start: datetime
    end: datetime | None

    def active(self, now: datetime) -> bool:
        return self.start <= now and (self.end is None or now < self.end)


@dataclass(frozen=True, slots=True, repr=False)
class _FollowUp:
    """Fixed mapping v1, openPractice to openCRM for one relationship follow-up.

    Only the verified contact reference and task reference are in scope.
    Patient/organization identity, authority and dates stay local.
    """

    party: str
    verified_link: str
    authority: str
    expires_at: datetime
    issued_at: datetime


@dataclass(frozen=True, slots=True)
class Decision:
    practice: str
    reference: str
    at: datetime
    status: str
    mapping: str = "openCRM.follow-up.v1"
    fields: tuple[str, ...] = ("verified_link", "task_reference")


class Relationships:
    """One synthetic practice. Role provenance comes from the originating event.

    Registration and service are openPractice decisions. Only the lead stage
    originates in openCRM. A Party reference cannot switch person/organization.
    """

    def __init__(self, practice: str, *, clock=lambda: datetime.now(timezone.utc),
                 permitted: Callable[[str, str, str], bool] | None = None):
        _references(practice)
        self._practice = practice
        self._clock = clock
        self._permitted = permitted
        self._lock = RLock()
        self._patients: dict[str, _Registration] = {}
        self._leads: dict[str, _Lead] = {}
        self._sites: dict[tuple[str, str], _Service] = {}
        self._tasks: dict[str, _FollowUp] = {}
        self._status: dict[str, str] = {}
        self._decisions: list[Decision] = []

    def register_patient(self, patient: str, *, guarantor: str, authority: str) -> None:
        _references(patient, guarantor, authority)
        with self._lock:
            if patient in self._leads or guarantor in self._leads:
                raise ValueError("Check the person references.")
            prior = self._patients.get(patient)
            if prior and (prior.guarantor, prior.authority) != (guarantor, authority):
                raise ValueError("Review the existing registration before changing it.")
            self._patients.setdefault(patient, _Registration(guarantor, authority, _instant(self._clock())))

    def prospect(self, organization: str, *, stage: str, authority: str) -> None:
        _references(organization, authority)
        if stage not in ("lead", "contact", "meeting", "negotiation"):
            raise ValueError("Unknown opportunity stage.")
        with self._lock:
            if organization in self._patients or any(
                    p.guarantor == organization for p in self._patients.values()):
                raise ValueError("Check the organization reference.")
            prior = self._leads.get(organization)
            if not prior or (prior.stage, prior.authority) != (stage, authority):
                self._leads[organization] = _Lead(stage, authority, _instant(self._clock()))

    def onboard(self, organization: str, site: str, *, confirmed: bool = False,
                starts_at: datetime, authority: str, ends_at: datetime | None = None) -> None:
        _references(organization, site, authority)
        service = _Service(authority, _instant(starts_at), None if ends_at is None else _instant(ends_at))
        if service.end is not None and service.end <= service.start:
            raise ValueError("Service must have a positive duration.")
        with self._lock:
            if confirmed is not True or organization not in self._leads:
                raise PermissionError("Confirmed onboarding for a known organization is required.")
            if self._sites.setdefault((organization, site), service) != service:
                raise ValueError("Review the existing site relationship before changing it.")

    def serves(self, organization: str, site: str) -> bool:
        with self._lock:
            service = self._sites.get((organization, site))
            return service is not None and service.active(_instant(self._clock()))

    def roles(self, party: str) -> frozenset[str]:
        with self._lock:
            return self._roles_at(party, _instant(self._clock()))

    def _roles_at(self, party: str, now: datetime) -> frozenset[str]:
        if party in self._leads:
            sites = [s for (org, _), s in self._sites.items() if org == party]
            if any(s.active(now) for s in sites):
                return frozenset(("facility", "customer"))
            return frozenset() if any(s.start <= now for s in sites) else frozenset(("lead",))
        roles = set()
        if party in self._patients and self._patients[party].at <= now:
            roles.update(("patient", "customer"))
        if any(p.guarantor == party and p.at <= now for p in self._patients.values()):
            roles.add("guarantor")
        return frozenset(roles)

    def authorize_follow_up(self, reference: str, party: str, *, verified_link: str,
                            authority: str, expires_at: datetime) -> None:
        """One practice-verified match and permission for one task, never a general sync."""
        _references(reference, party, verified_link, authority)
        with self._lock:
            now = _instant(self._clock())
            prior = self._tasks.get(reference)
            task = _FollowUp(party, verified_link, authority, _instant(expires_at),
                             prior.issued_at if prior else now)
            if prior == task:
                return
            if prior or any((t.party == party) != (t.verified_link == verified_link)
                            for t in self._tasks.values()):
                raise ValueError("Review the conflicting follow-up or contact link.")
            if task.expires_at <= now or not self._allowed(task, now):
                raise PermissionError("Follow-up requires current authorization.")
            self._tasks[reference] = task
            self._record(reference, now, "pending")

    def _allowed(self, task: _FollowUp, now: datetime) -> bool:
        if "customer" not in self._roles_at(task.party, now):
            return False
        return (self._permitted is None or
                self._permitted(self._practice, task.party, task.authority) is True)

    def _record(self, reference: str, now: datetime, status: str) -> str:
        self._status[reference] = status
        self._decisions.append(Decision(self._practice, reference, now, status))
        return status

    def attempt(self, reference: str, *, online: bool) -> str:
        """Recheck eligibility even on retry. Simulated is terminal and performs no I/O."""
        with self._lock:
            task = self._tasks[reference]
            status = self._status[reference]
            if status not in ("pending", "restricted"):
                return status
            now = _instant(self._clock())
            if now >= task.expires_at:
                return self._record(reference, now, "expired")
            allowed = now >= task.issued_at and self._allowed(task, now)
            if self._status[reference] == "withdrawn":
                return "withdrawn"
            if not allowed:
                return self._record(reference, now, "restricted")
            return self._record(reference, now, "simulated" if online is True else "pending")

    def withdraw(self, reference: str) -> None:
        with self._lock:
            if self._status[reference] in ("pending", "restricted"):
                self._record(reference, _instant(self._clock()), "withdrawn")

    def status(self, reference: str) -> str | None:
        with self._lock:
            return self._status.get(reference)

    @property
    def decisions(self) -> tuple[Decision, ...]:
        with self._lock:
            return tuple(self._decisions)
