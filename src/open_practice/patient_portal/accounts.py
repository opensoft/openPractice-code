"""In-memory portal policy for synthetic practice workflows.

Only a trusted adapter may call PortalAccounts. It authenticates the actor upstream
and supplies decisions already verified by the receiving practice. PortalSession
exposes account selection and access checks, never an approval operation. The
registry owns matching and patient creation. This module stores opaque references
and does not issue credentials, query charts or grant access from CRM status.
"""

from dataclasses import dataclass
from datetime import datetime, timezone
from threading import Lock
from typing import Callable, Iterable
from uuid import uuid4


_OPERATIONS = {
    "patient": {"view", "schedule", "intake", "check_in", "documents", "balances", "pay"},
    "facility": {"roster", "schedule", "finance", "audit", "administer", "coordinate"},
    "staff": {"view", "schedule", "review", "manage_coverage", "conduct_rounds", "manage_relationships", "manage_billing"},
}
_DENIED = "This account cannot perform the requested operation."


def _references(*values: str) -> None:
    if any(not isinstance(v, str) or not v or v.strip() != v for v in values):
        raise ValueError("Expected nonempty, canonical references.")


def _instant(value: datetime) -> datetime:
    if not isinstance(value, datetime) or value.utcoffset() is None:
        raise ValueError("Portal times must include an offset.")
    return value.astimezone(timezone.utc)


@dataclass(frozen=True, slots=True)
class Member:
    """One reviewed intake form reference and the applicant's claimed relationship."""

    ref: str
    relationship: str

    def __post_init__(self):
        _references(self.ref)
        if self.relationship not in ("self", "dependent"):
            raise ValueError("Choose self or dependent.")


@dataclass(frozen=True, slots=True)
class Grant:
    """One account on My Accounts. The grant ID changes on reissue."""

    id: str
    practice: str
    kind: str
    subject: str
    site: str | None
    relationship: str
    operations: frozenset[str]
    expires_at: datetime | None


@dataclass(frozen=True, slots=True)
class _Approval:
    actor: str
    grant: Grant
    evidence: str
    issued_at: datetime
    request_id: str | None

    def matches_scope(self, actor: str, practice: str, kind: str, subject: str) -> bool:
        # Staff bindings are global and survive the end of a practice assignment.
        if kind == self.grant.kind == "staff":
            if (self.actor == actor) != (self.grant.subject == subject):
                raise ValueError("Conflicting staff identity.")
        return (self.actor, self.grant.practice, self.grant.kind) == (actor, practice, kind)

    def is_replay(self, *, active: bool, same_account: bool, request_id: str | None,
                  evidence: str, rights: frozenset[str], end: datetime | None) -> bool:
        """A repeated request or account proof must reproduce the active decision."""
        same_request = request_id is not None and self.request_id == request_id
        same_proof = same_account and self.evidence == evidence
        if not same_request and not same_proof:
            return False
        if (active and same_proof and self.request_id == request_id
                and self.grant.operations == rights and self.grant.expires_at == end):
            return True
        raise ValueError("A prior decision cannot be changed by retrying.")


@dataclass(frozen=True, slots=True)
class AccessDecision:
    """The grant references preserve the exact approval, subject and proof in effect."""

    at: datetime
    actor: str
    operation: str
    grant_ids: tuple[str, ...]
    allowed: bool


@dataclass(frozen=True, slots=True, repr=False)
class _Invitation:
    """An undelivered synthetic invitation for one verified local account."""

    reference: str
    actor: str
    operations: frozenset[str]
    issued_at: datetime
    expires_at: datetime


class PortalAccounts:
    """Practice authority. One lock serializes review, revocation and policy checks."""

    def __init__(self, clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc)):
        self._clock = clock
        self._lock = Lock()
        self._submissions: dict[tuple[str, str, str, str], tuple[str, ...]] = {}
        self._requests: dict[str, tuple[str, str, Member]] = {}
        self._invitations: dict[tuple[str, str], _Invitation] = {}
        self._invitation_refs: set[str] = set()
        self._approvals: dict[str, _Approval] = {}
        self._revoked: dict[str, datetime] = {}
        self._decisions: list[AccessDecision] = []

    def sign_in(self, actor: str, *, verified: bool = False) -> "PortalSession":
        """Accept an existing, verified local account from the login adapter."""
        return PortalSession(self, actor, verified=verified)

    def invite_patient(self, actor: str, practice: str, patient_id: str, *,
                       operations: Iterable[str], expires_at: datetime) -> str:
        """Record a trusted decision to invite. A replacement retires the previous reference."""
        _references(actor, practice, patient_id)
        rights = frozenset(operations)
        if not rights or not rights.issubset(_OPERATIONS["patient"]):
            raise ValueError("Choose explicit patient operations.")
        end = _instant(expires_at)
        with self._lock:
            now = _instant(self._clock())
            if end <= now:
                raise ValueError("Invitation has expired.")
            if any(a.actor == actor and a.grant.practice == practice and a.grant.kind == "patient"
                   and a.grant.subject == patient_id and self._active(a.grant, now)
                   for a in self._approvals.values()):
                raise ValueError("Review the existing approval before inviting this account.")
            invite = _Invitation(uuid4().hex, actor, rights, now, end)
            self._invitations[practice, patient_id] = invite
            self._invitation_refs.add(invite.reference)
            return invite.reference

    def revoke_invitation(self, reference: str) -> None:
        """Retiring an outdated reference cannot cancel its replacement."""
        with self._lock:
            key = next((scope for scope, invite in self._invitations.items()
                        if invite.reference == reference), None)
            if key is not None:
                del self._invitations[key]

    def accept_invitation(self, session: "PortalSession", reference: str, *,
                          actor: str, practice: str, patient_id: str, evidence: str) -> Grant:
        """Bind once after independent verification of this actor, practice and patient.

        The adapter supplies the verified scope and proof reference. The invite sets
        the allowed operations and redemption deadline. It is never its own proof.
        """
        _references(actor, practice, patient_id, evidence)
        with self._lock:
            session._check_session()
            invite = self._invitations.get((practice, patient_id))
            now = _instant(self._clock())
            if (session._store is not self or session._actor != actor or invite is None
                    or invite.actor != actor or invite.reference != reference
                    or not invite.issued_at <= now < invite.expires_at or evidence == reference):
                raise PermissionError(_DENIED)
            return self._issue(actor, practice, "patient", patient_id, None, "self",
                               evidence, invite.operations, None, uuid4().hex, now=now)

    def approve_patient(self, request_id: str, patient_id: str, *, evidence: str,
                        operations: Iterable[str], expires_at: datetime | None = None) -> Grant:
        """Resolve a single request after practice registry review and proof of authority."""
        rights = frozenset(operations)
        with self._lock:
            if request_id not in self._requests:
                raise ValueError("Unknown intake request.")
            actor, practice, member = self._requests[request_id]
            return self._issue(actor, practice, "patient", patient_id, None, member.relationship,
                               evidence, rights, expires_at, request_id, now=_instant(self._clock()))

    def add_login(self, actor: str, practice: str, kind: str, subject: str, *,
                  evidence: str, operations: Iterable[str], site: str | None = None,
                  expires_at: datetime | None = None) -> Grant:
        """Link a verified staff assignment or a named facility site membership."""
        if kind == "facility":
            _references(site)
        elif kind != "staff" or site is not None:
            raise ValueError("Expected a staff assignment or facility membership.")
        rights = frozenset(operations)
        with self._lock:
            return self._issue(actor, practice, kind, subject, site, kind,
                               evidence, rights, expires_at, None, now=_instant(self._clock()))

    def _check_evidence(self, kind, practice, request_id, evidence):
        """A proof can reproduce one decision, including across separate reviews."""
        if kind != "patient":
            return
        if evidence in self._requests or evidence in self._invitation_refs:
            raise ValueError("An intake receipt or invitation cannot verify authority.")
        if any(a.grant.kind == "patient" and a.grant.practice == practice
               and a.evidence == evidence and a.request_id != request_id for a in self._approvals.values()):
            raise ValueError("Supply separate proof for each patient decision.")

    def _issue(self, actor, practice, kind, subject, site, relationship,
               evidence, rights, expires_at, request_id, *, now):
        _references(actor, practice, subject, evidence)
        self._check_evidence(kind, practice, request_id, evidence)
        if not rights or not rights.issubset(_OPERATIONS[kind]):
            raise ValueError("Choose explicit operations permitted for this account.")
        end = None if expires_at is None else _instant(expires_at)
        if end is not None and end <= now:
            raise ValueError("Approval has expired.")

        for approval in self._approvals.values():
            if not approval.matches_scope(actor, practice, kind, subject):
                continue
            prior = approval.grant
            same_account = (prior.subject, prior.site) == (subject, site)
            active = self._active(prior, now)
            if approval.is_replay(active=active, same_account=same_account, request_id=request_id,
                                  evidence=evidence, rights=rights, end=end):
                return prior
            if active and (same_account or relationship == prior.relationship == "self"):
                raise ValueError("Review the existing approval before changing it.")

        grant = Grant(uuid4().hex, practice, kind, subject, site, relationship, rights, end)
        self._approvals[grant.id] = _Approval(actor, grant, evidence, now, request_id)
        if kind == "patient":
            self._retire_invitation(actor, practice, subject)
        return grant

    def _retire_invitation(self, actor: str, practice: str, patient_id: str) -> None:
        # A fresh review supersedes an earlier invitation even after access ends.
        pending = self._invitations.get((practice, patient_id))
        if pending and pending.actor == actor:
            del self._invitations[practice, patient_id]

    def revoke(self, grant_id: str) -> None:
        with self._lock:
            if grant_id not in self._approvals:
                raise ValueError("Unknown grant.")
            self._revoked.setdefault(grant_id, _instant(self._clock()))

    def _active(self, grant: Grant, now: datetime) -> bool:
        return (grant.id not in self._revoked and self._approvals[grant.id].issued_at <= now
                and (grant.expires_at is None or now < grant.expires_at))

    @property
    def decisions(self) -> tuple[AccessDecision, ...]:
        with self._lock:
            return tuple(self._decisions)


class PortalSession:
    """A single verified browser session. Selections also distinguish repeat switches."""

    def __init__(self, store: PortalAccounts, actor: str, *, verified: bool = False):
        if verified is not True:
            raise PermissionError("Verified sign-in required.")
        _references(actor)
        self._store = store
        self._actor = actor
        self._selection: str | None = None
        self._current: str | None = None
        self._closed = False

    def _check_session(self) -> None:
        if self._closed:
            raise PermissionError(_DENIED)

    def logout(self) -> None:
        with self._store._lock:
            self._closed = True
            self._selection = self._current = None

    def add_choices(self) -> tuple[str, ...]:
        with self._store._lock:
            self._check_session()
            linked = any(a.actor == self._actor and a.grant.kind == "staff"
                         for a in self._store._approvals.values())
            return ("patient", "facility") if linked else ("patient", "facility", "staff")

    def register_family(self, practice: str, submission_id: str,
                        members: Iterable[Member]) -> tuple[str, ...]:
        """Submit self, dependents or both. Receipts reveal no registry match or grant."""
        _references(practice, submission_id)
        forms = tuple(members)
        if (not forms or not all(isinstance(m, Member) for m in forms)
                or len({m.ref for m in forms}) != len(forms)
                or sum(m.relationship == "self" for m in forms) > 1):
            raise ValueError("Provide distinct intake forms and at most one self registration.")
        return self._submit(practice, "register", submission_id, forms)

    def request_link(self, practice: str, submission_id: str, form_ref: str) -> str:
        """Request private matching for oneself without claiming a patient identifier."""
        _references(practice, submission_id)
        return self._submit(practice, "link", submission_id, (Member(form_ref, "self"),))[0]

    def _submit(self, practice: str, purpose: str, submission_id: str,
                forms: tuple[Member, ...]) -> tuple[str, ...]:
        key = self._actor, practice, purpose, submission_id
        with self._store._lock:
            self._check_session()
            if key in self._store._submissions:
                requests = self._store._submissions[key]
                if tuple(self._store._requests[r][2] for r in requests) != forms:
                    raise ValueError("This submission already has different intake forms.")
                return requests

            requests = tuple(uuid4().hex for _ in forms)
            for request_id, form in zip(requests, forms):
                self._store._requests[request_id] = (self._actor, practice, form)
            self._store._submissions[key] = requests
            return requests

    def _accounts(self, now: datetime) -> tuple[Grant, ...]:
        self._check_session()
        return tuple(a.grant for a in self._store._approvals.values()
                     if a.actor == self._actor and self._store._active(a.grant, now))

    def my_accounts(self) -> tuple[Grant, ...]:
        with self._store._lock:
            return self._accounts(_instant(self._store._clock()))

    def switch(self, grant_id: str) -> str:
        with self._store._lock:
            self._selection = self._current = None
            if not any(g.id == grant_id for g in self._accounts(_instant(self._store._clock()))):
                raise PermissionError(_DENIED)
            self._current = grant_id
            self._selection = uuid4().hex
            return self._selection

    def _decide(self, now, operation, grants, valid):
        allowed = valid and all(operation in g.operations for g in grants)
        self._store._decisions.append(AccessDecision(
            now, self._actor, operation, tuple(g.id for g in grants), allowed
        ))
        if not allowed:
            raise PermissionError(_DENIED)

    def require(self, selection: str, operation: str) -> Grant:
        """Check the current context at use time, including for late responses."""
        with self._store._lock:
            now = _instant(self._store._clock())
            grants = tuple(g for g in self._accounts(now) if g.id == self._current)
            self._decide(now, operation, grants, bool(grants) and self._selection == selection)
            return grants[0]

    def require_patients(self, practice: str, patient_ids: Iterable[str], operation: str,
                         *, selection: str | None = None) -> tuple[Grant, ...]:
        """Check the whole group. Pass the original selection for delayed work."""
        if isinstance(patient_ids, str):
            raise ValueError("Provide a group of patients.")
        subjects = tuple(patient_ids)
        if not subjects or len(set(subjects)) != len(subjects):
            raise ValueError("Choose one or more distinct patients.")
        _references(practice, *subjects)
        with self._store._lock:
            now = _instant(self._store._clock())
            patients = {g.subject: g for g in self._accounts(now)
                        if g.kind == "patient" and g.practice == practice}
            grants = tuple(patients[p] for p in subjects if p in patients)
            valid = ((selection is None or self._selection == selection)
                     and any(g.id == self._current for g in patients.values())
                     and len(grants) == len(subjects))
            self._decide(now, operation, grants, valid)
            return grants
