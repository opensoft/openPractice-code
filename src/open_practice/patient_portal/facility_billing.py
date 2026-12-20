"""Synthetic decisions for one dated facility agreement. No posting or settlement.

A trusted practice adapter supplies service determinations in integer cents.
All facility outputs go through one projection. A deferred request retains
references and a permission ceiling, never a copy of the disclosed amounts.
"""

from dataclasses import dataclass, replace
from datetime import datetime, timezone
from threading import Lock
from uuid import uuid4

from .accounts import PortalAccounts, PortalSession, _instant, _references
from .roster import FacilityRoster


FIELDS = ("patient_billed", "patient_paid", "insurance_billed", "insurance_paid")
_DENIED = "Unavailable in this billing context."


@dataclass(frozen=True, slots=True)
class Agreement:
    practice: str
    organization: str
    site: str
    version: str
    start: datetime
    end: datetime | None = None

    def __post_init__(self):
        _references(self.practice, self.organization, self.site, self.version)
        object.__setattr__(self, "start", _instant(self.start))
        if self.end is not None:
            object.__setattr__(self, "end", _instant(self.end))
            if self.end <= self.start:
                raise ValueError("Invalid agreement period.")

    def covers(self, at: datetime) -> bool:
        instant = _instant(at)
        return self.start <= instant and (self.end is None or instant < self.end)


@dataclass(frozen=True, slots=True)
class Service:
    reference: str
    resident: str
    at: datetime
    guarantor: str

    def __post_init__(self):
        _references(self.reference, self.resident, self.guarantor)
        object.__setattr__(self, "at", _instant(self.at))


@dataclass(frozen=True, slots=True)
class Allocation:
    """Confirmed amounts only. Estimates stay in held. No payment is inferred."""

    adjusted: int
    facility: int
    patient_billed: int
    insurance_billed: int
    patient_paid: int | None = None
    insurance_paid: int | None = None
    held: int = 0

    def __post_init__(self):
        amounts = (self.adjusted, self.facility, self.patient_billed, self.insurance_billed, self.held)
        if any(type(n) is not int or n < 0 for n in amounts) or sum(amounts[1:]) != self.adjusted:
            raise ValueError("Reconcile confirmed and held shares to the adjusted cents.")
        for paid, billed in ((self.patient_paid, self.patient_billed),
                             (self.insurance_paid, self.insurance_billed)):
            if paid is not None and (type(paid) is not int or not 0 <= paid <= billed):
                raise ValueError("A confirmed payment must fit its own share.")

    def project(self, fields: frozenset[str]) -> dict[str, int]:
        # Unresolved service lines never disclose provisional third-party figures.
        values = {"facility": self.facility} if self.facility or not self.held else {}
        if not self.held:
            for field in FIELDS:
                value = getattr(self, field)
                if field in fields and value is not None:
                    values[field] = value
        return values


@dataclass(frozen=True, slots=True)
class _Revision:
    service: Service
    allocation: Allocation
    replaces: str | None


@dataclass(frozen=True, slots=True)
class Decision:
    agreement: Agreement
    at: datetime
    actor: str
    action: str
    reference: str | None
    allowed: bool
    fields: frozenset[str]
    authority: str | None = None
    expires_at: datetime | None = None

    def current_fields(self, now: datetime) -> frozenset[str]:
        if self.at <= now and (self.expires_at is None or now < self.expires_at):
            return self.fields
        return frozenset()


@dataclass(frozen=True, slots=True)
class _Request:
    reference: str
    grant: str
    fields: frozenset[str]
    permission: Decision | None


class FacilityBilling:
    """One in-memory agreement. The practice and per-service permissions default off."""

    def __init__(self, store: PortalAccounts, roster: FacilityRoster, agreement: Agreement, *,
                 clock=lambda: datetime.now(timezone.utc)):
        self._store, self._roster, self._agreement = store, roster, agreement
        self._clock = clock
        self._lock = Lock()
        self._history: dict[str, _Revision] = {}
        self._current: dict[str, str] = {}
        self._admissions: dict[str, datetime] = {}
        self._visibility: Decision | None = None
        self._permissions: dict[str, Decision] = {}
        self._requests: dict[str, _Request] = {}
        self._decisions: list[Decision] = []

    def record(self, service: Service, allocation: Allocation, *, decision: str,
               replaces: str | None = None) -> None:
        """Trusted decision input. Replaying an older version never restores it."""
        _references(decision)
        revision = _Revision(service, allocation, replaces)
        with self._lock:
            if decision in self._history:
                if self._history[decision] != revision:
                    raise ValueError("This determination already has different terms.")
                return
            if not self._agreement.covers(service.at) or service.at > _instant(self._clock()):
                raise ValueError("No applicable service-date terms.")
            current = self._current.get(service.reference)
            if current != replaces or (current and self._history[current].service != service):
                raise ValueError("Review the current determination before correcting it.")
            if current is None:
                period = self._period(service.resident)
                if period is None or not period.contains(service.at) or not self._roster.is_current(period):
                    raise ValueError("No matching service period.")
                self._admissions[service.reference] = period.start
            self._history[decision] = revision
            self._current[service.reference] = decision

    def _period(self, resident):
        a = self._agreement
        return self._roster.active_period(a.practice, a.organization, a.site, resident)

    def _require(self, session: PortalSession, selection: str, kind: str):
        if session._store is not self._store:
            raise PermissionError(_DENIED)
        grant = session.require(selection, "finance" if kind == "facility" else "manage_billing")
        agreement = self._agreement
        if grant.kind != kind or grant.practice != agreement.practice:
            raise PermissionError(_DENIED)
        if kind == "facility" and (grant.subject, grant.site) != (agreement.organization, agreement.site):
            raise PermissionError(_DENIED)
        return grant

    def _line(self, session, selection, kind, reference):
        self._require(session, selection, kind)
        if reference not in self._current:
            raise PermissionError(_DENIED)
        revision = self._history[self._current[reference]]
        line = revision.service
        period = self._period(line.resident)
        if (period is None or period.start != self._admissions[reference]
                or not period.contains(line.at) or not self._roster.is_current(period)):
            raise PermissionError(_DENIED)
        # Both roster reads may take time. Refresh the grant and clock after the last one.
        grant = self._require(session, selection, kind)
        now = _instant(self._clock())
        if not period.contains(now) or not self._agreement.covers(now) or line.at > now:
            raise PermissionError(_DENIED)
        return revision, grant, now

    def set_visibility(self, session, selection, fields, *, authority, expires_at=None):
        self._change(session, selection, "visibility", None, fields, authority, expires_at)

    def authorize(self, session, selection, reference, *, authority, fields=FIELDS, expires_at=None):
        _references(reference)
        self._change(session, selection, "authorize", reference, fields, authority, expires_at)

    def withdraw(self, session, selection, reference, *, authority):
        _references(reference)
        self._change(session, selection, "withdraw", reference, (), authority, None)

    def _change(self, session, selection, action, reference, fields, authority, expires_at):
        _references(authority)
        rights = frozenset(fields)
        end = None if expires_at is None else _instant(expires_at)
        with self._lock:
            try:
                if action == "authorize":
                    _, _, now = self._line(session, selection, "staff", reference)
                else:
                    self._require(session, selection, "staff")
                    now = _instant(self._clock())
            except PermissionError:
                self._deny(session, action, reference)
            if not rights.issubset(FIELDS) or (end is not None and end <= now):
                raise ValueError("Invalid disclosure fields or deadline.")
            change = Decision(self._agreement, now, session._actor, action, reference,
                              True, rights, authority, end)
            self._decisions.append(change)
            if reference is None:
                self._limit_requests(change)
            else:
                self._permissions[reference] = change

    def _limit_requests(self, change: Decision):
        # A later re-enable must not restore revoked fields to an older request.
        prior = self._visibility
        retained = prior.current_fields(change.at) & change.fields if prior else frozenset()
        for token, request in self._requests.items():
            self._requests[token] = replace(request, fields=request.fields & retained)
        self._visibility = change

    def _deny(self, session, action, reference):
        now = _instant(self._clock())
        self._decisions.append(Decision(self._agreement, now, session._actor, action,
                                        reference, False, frozenset()))
        raise PermissionError(_DENIED) from None

    def practice_view(self, session, selection, reference):
        """Return the current determination and settings only to practice billing staff."""
        with self._lock:
            try:
                revision, _, now = self._line(session, selection, "staff", reference)
            except PermissionError:
                self._deny(session, "practice_view", reference)
            visible = self._visibility.current_fields(now) if self._visibility else frozenset()
            permission = self._permissions.get(reference)
            approved = permission.current_fields(now) if permission else frozenset()
            self._decisions.append(Decision(self._agreement, now, session._actor, "practice_view",
                                            reference, True, frozenset(FIELDS)))
            return revision.allocation, visible, approved

    def view(self, session, selection, reference) -> dict[str, int]:
        return self._output(session, selection, reference, "view")

    def defer(self, session, selection, reference) -> str:
        return self._output(session, selection, reference, "defer")

    def collect(self, session, selection, token) -> dict[str, int]:
        return self._output(session, selection, token, "collect")

    def _output(self, session, selection, key, action):
        with self._lock:
            request = None
            reference = key
            if action == "collect":
                request = self._requests.get(key)
                if request is None:
                    self._deny(session, action, None)
                reference = request.reference
            try:
                revision, grant, now = self._line(session, selection, "facility", reference)
                if request and request.grant != grant.id:
                    raise PermissionError(_DENIED)
            except PermissionError:
                self._deny(session, action, reference)
            permission = self._permissions.get(reference)
            fields = frozenset()
            if self._visibility and permission:
                fields = self._visibility.current_fields(now) & permission.current_fields(now)
            if request:
                fields = fields & request.fields if request.permission is permission else frozenset()
            values = revision.allocation.project(fields)
            self._decisions.append(Decision(self._agreement, now, session._actor, action,
                                            reference, True, frozenset(values)))
            if action == "defer":
                token = uuid4().hex
                self._requests[token] = _Request(reference, grant.id, frozenset(values), permission)
                return token
            return values

    @property
    def decisions(self) -> tuple[Decision, ...]:
        """Trusted practice audit. Portal callers receive only the projected amounts."""
        with self._lock:
            return tuple(self._decisions)
