"""Synthetic reminder previews and check-in for independent family appointments.

One instance serves one practice. Trusted adapters look up the current booking
and the actor's current rights for that exact appointment. They must supply
consistent snapshots and never call back into the coordinator. No message,
clinical record or calendar update is produced.
"""

from collections.abc import Callable, Iterable
from contextlib import contextmanager
from dataclasses import dataclass
from threading import Lock

from .group_scheduling import Appointment, _references


_DENIED = "Refresh the selection and check appointment access."


@dataclass(frozen=True, slots=True, repr=False)
class Permissions:
    """Return None for no access. Destination must be an approved opaque reference."""

    ready: bool = False
    intake_complete: bool = False
    check_in: bool = False
    disclose: bool = False
    destination: str | None = None

    def __post_init__(self):
        if any(type(flag) is not bool for flag in (self.ready, self.intake_complete, self.check_in, self.disclose)):
            raise ValueError("Use explicit readiness, intake and permission flags.")
        if self.destination is not None:
            _references(self.destination)


@dataclass(frozen=True, slots=True, repr=False)
class Reminder:
    combined: bool
    reason: str
    destination: str | None = None
    references: tuple[str, ...] = ()


class FamilyCoordination:
    """Serialize local check-ins. A new appointment revision needs its own check-in."""

    def __init__(
        self, practice: str, *, current: Callable[[str], Appointment | None],
        permissions: Callable[[str, str, Appointment], Permissions | None],
    ):
        _references(practice)
        self._practice = practice
        self._current = current
        self._permissions = permissions
        self._checked: set[Appointment] = set()
        self._lock = Lock()

    def _validate(self, visits: tuple[Appointment, ...]) -> None:
        for visit in visits:
            if type(visit) is not Appointment or visit.cancelled or self._current(visit.reference) != visit:
                raise PermissionError(_DENIED)

    def _grant(self, actor: str, visit: Appointment) -> Permissions:
        grant = self._permissions(actor, self._practice, visit)
        if type(grant) is not Permissions:
            raise PermissionError(_DENIED)
        return grant

    def _snapshot(self, actor: str, visits: tuple[Appointment, ...]) -> tuple[Permissions, ...]:
        _references(actor)
        self._validate(visits)
        grants = tuple(self._grant(actor, visit) for visit in visits)
        # A later appointment or grant lookup can outlive an earlier one.
        # Compare both sources and finish with the decision at point of use.
        for _ in range(2):
            self._validate(visits)
            if grants != tuple(self._grant(actor, visit) for visit in visits):
                raise PermissionError(_DENIED)
        return grants

    @contextmanager
    def guard_move(self, originals: tuple[Appointment, ...]):
        """Keep check-in and the calendar's authorized move confirmation mutually exclusive."""
        with self._lock:
            if self._checked.intersection(originals):
                raise PermissionError(_DENIED)
            yield

    def reminder(self, actor: str, selected: Iterable[Appointment]) -> Reminder:
        """Preview only the explicit selection. Never silently drop a member."""
        visits = tuple(selected)
        if not visits:
            raise ValueError("Select an appointment.")
        with self._lock:
            grants = self._snapshot(actor, visits)
            if len({v.group for v in visits}) != 1 or len({v.patient for v in visits}) != len(visits):
                raise ValueError("Select distinct patients from one family booking.")
            if len(visits) == 1:
                return Reminder(False, "A combined reminder needs more than one appointment.")
            if not all(g.disclose for g in grants):
                return Reminder(False, "Each patient must allow a shared reminder.")
            destination = grants[0].destination
            if destination is None or any(g.destination != destination for g in grants):
                return Reminder(False, "Everyone must approve the same destination.")
            return Reminder(True, "Combined reminder preview only.", destination,
                            tuple(v.reference for v in visits))

    def _status(self, actor: str, visit: Appointment) -> str:
        grant, = self._snapshot(actor, (visit,))
        if not grant.check_in:
            return "restricted"
        if visit in self._checked:
            return "checked_in"
        if not grant.ready:
            return "not_ready"
        if not grant.intake_complete:
            return "intake_required"
        return "ready"

    def status(self, actor: str, visit: Appointment) -> str:
        with self._lock:
            return self._status(actor, visit)

    def check_in(self, actor: str, visit: Appointment) -> str:
        """Record only this eligible appointment, once per exact current revision."""
        with self._lock:
            status = self._status(actor, visit)
            if status == "ready":
                self._checked.add(visit)
                return "checked_in"
            return status
