"""One synthetic review of a missed appointment and a later replacement.

The trusted scheduling adapter chooses the candidate. Only the opaque token
returns from the portal. Taking the pair neither reserves nor books capacity.
"""

from dataclasses import dataclass
from threading import Lock
from uuid import uuid4

from .accounts import PortalAccounts, PortalSession
from .facility_calendar import CalendarVisit, FacilityCalendar
from .roster import FacilityRoster
from .visit_readiness import VisitReadiness


_STALE = "Refresh the missed visit and review the replacement."


@dataclass(frozen=True, slots=True, repr=False)
class _Review:
    token: str
    session: PortalSession
    selection: str
    original: CalendarVisit
    candidate: CalendarVisit


def _scope(visit: CalendarVisit):
    return visit.practice, visit.organization, visit.site, visit.resident, visit.service_start


class RebookingReview:
    """Keep one active proposal per walkthrough. Never hold the lock across adapter reads."""

    def __init__(self, store: PortalAccounts, roster: FacilityRoster, readiness: VisitReadiness):
        if readiness._store is not store or readiness._roster is not roster:
            raise ValueError("Use the same account and service authority for readiness and review.")
        self._store, self._roster, self._readiness = store, roster, readiness
        self._lock = Lock()
        self._current: object | None = None

    def _check(self, review: _Review) -> None:
        original, candidate = review.original, review.candidate
        if type(original) is not CalendarVisit or type(candidate) is not CalendarVisit:
            raise ValueError("Provide two calendar visits.")
        if _scope(original) != _scope(candidate):
            raise PermissionError(_STALE)
        if (candidate.start.date() <= original.start.date() or candidate.start < original.end
                or candidate.end - candidate.start != original.end - original.start):
            raise ValueError("Keep the full visit duration and choose a later date.")

        session, selection = review.session, review.selection
        if self._readiness.outcomes(session, selection).get(original) != "queued":
            raise PermissionError(_STALE)
        # Recheck both complete intervals after the round progress callback.
        pair = original, candidate
        calendar = FacilityCalendar(self._store, self._roster, lambda: pair)
        if calendar.entries(session, selection) != pair:
            raise PermissionError(_STALE)
        grant = session.require(selection, "coordinate")
        if grant.expires_at is not None and candidate.end > grant.expires_at:
            raise PermissionError(_STALE)

    def prepare(self, session: PortalSession, selection: str, original: CalendarVisit,
                candidate: CalendarVisit) -> str:
        pending = object()
        with self._lock:
            self._current = pending
        review = _Review(uuid4().hex, session, selection, original, candidate)
        self._check(review)
        with self._lock:
            if self._current is not pending:
                raise PermissionError(_STALE)
            self._current = review
        return review.token

    def take(self, session: PortalSession, selection: str, token: str) -> tuple[CalendarVisit, CalendarVisit]:
        """Consume before revalidation so concurrent attempts and stale retries cannot succeed."""
        with self._lock:
            review = self._current
            if (not isinstance(review, _Review) or review.session is not session
                    or review.selection != selection or type(token) is not str or review.token != token):
                raise PermissionError(_STALE)
            pending = object()
            self._current = pending
        self._check(review)
        with self._lock:
            if self._current is not pending:
                raise PermissionError(_STALE)
            self._current = None
        return review.original, review.candidate

    def cancel(self) -> None:
        with self._lock:
            self._current = None
