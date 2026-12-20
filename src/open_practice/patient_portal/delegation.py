"""Synthetic, practice-scoped representative permission checks (WP-07).

A trusted practice adapter supplies the independently verified relationship.
Only PortalAccounts holds approvals. A summary describes one permission and
never contains a schedule, financial data, contact information or a credential.
"""

from dataclasses import dataclass
from datetime import datetime
from typing import Iterable
from uuid import uuid4

from .accounts import Grant, Member, PortalAccounts, PortalSession, _DENIED, _instant, _references


@dataclass(frozen=True, slots=True)
class Summary:
    practice: str
    subject: str
    operation: str
    expires_at: datetime


@dataclass(frozen=True, slots=True, repr=False)
class Decision:
    at: datetime
    actor: str
    practice: str
    subject: str | None
    operation: str | None
    action: str
    allowed: bool
    grant_id: str | None = None
    relationship: str | None = None
    evidence: str | None = None
    issued_at: datetime | None = None
    expires_at: datetime | None = None
    operations: frozenset[str] = frozenset()


@dataclass(frozen=True, slots=True, repr=False)
class _Pending:
    grant_id: str
    selection: str
    operation: str


class Delegation:
    """Use the account lock for selection, validity, evidence and the at-use audit."""

    def __init__(self, store: PortalAccounts, practice: str):
        _references(practice)
        self._store = store
        self._practice = practice
        self._pending: dict[str, _Pending] = {}
        self._decisions: list[Decision] = []

    def approve(self, session: PortalSession, subject: str, *, submission: str, evidence: str,
                operations: Iterable[str], expires_at: datetime) -> Grant:
        """Trusted synthetic practice review only. Never expose to a portal caller."""
        if session._store is not self._store:
            raise PermissionError(_DENIED)
        _references(subject, submission, evidence)
        end = _instant(expires_at)
        receipt, = session.register_family(self._practice, submission, [Member(subject, "dependent")])
        return self._store.approve_patient(receipt, subject, evidence=evidence,
                                           operations=operations, expires_at=end)

    def require(self, session: PortalSession, selection: str, subject: str, operation: str) -> Grant:
        """Check exactly one delegated operation in the currently selected patient."""
        with self._store._lock:
            return self._check(session, selection, subject, operation, "require")

    def defer(self, session: PortalSession, selection: str, subject: str, operation: str) -> str:
        """Keep only the original binding. Rebuild the summary at collection time."""
        with self._store._lock:
            grant = self._check(session, selection, subject, operation, "defer")
            reference = uuid4().hex
            self._pending[reference] = _Pending(grant.id, selection, operation)
            return reference

    def collect(self, session: PortalSession, selection: str, reference: str) -> Summary:
        with self._store._lock:
            request = self._pending.get(reference)
            prior = self._store._approvals[request.grant_id] if request else None
            if not prior or session._store is not self._store or prior.actor != session._actor:
                self._decisions.append(Decision(_instant(self._store._clock()), session._actor,
                                                self._practice, None, None, "collect", False))
                raise PermissionError(_DENIED)
            grant = self._check(session, selection, prior.grant.subject, request.operation,
                                "collect", request)
            return Summary(self._practice, grant.subject, request.operation, grant.expires_at)

    def _approval(self, session, subject, request):
        if session._store is not self._store:
            return None
        key = request.grant_id if request else session._current
        approval = self._store._approvals.get(key)
        if not approval or approval.actor != session._actor:
            return None
        grant = approval.grant
        if (grant.kind == "patient" and grant.relationship == "dependent"
                and grant.practice == self._practice and grant.subject == subject
                and grant.expires_at is not None):
            return approval
        return None

    def _check(self, session, selection, subject, operation, action, request=None):
        now = _instant(self._store._clock())
        approval = self._approval(session, subject, request)
        scope = now, session._actor, self._practice, subject, operation, action
        if not approval:
            self._decisions.append(Decision(*scope, False))
            raise PermissionError(_DENIED)
        grant = approval.grant
        valid = (not session._closed and session._current == grant.id
                 and session._selection == selection and self._store._active(grant, now)
                 and (request is None or request.selection == selection))
        allowed = False
        try:
            session._decide(now, operation, (grant,), valid)
            allowed = True
            return grant
        finally:
            self._decisions.append(Decision(*scope, allowed, grant.id, grant.relationship,
                                            approval.evidence, approval.issued_at,
                                            grant.expires_at, grant.operations))

    @property
    def decisions(self) -> tuple[Decision, ...]:
        """Trusted practice audit only. No opaque request references are recorded."""
        with self._store._lock:
            return tuple(self._decisions)
