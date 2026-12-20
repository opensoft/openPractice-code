"""Review one resident's available recurring visits without reserving capacity.

The scheduling adapter supplies the complete, current tuple on both calls. Only
the opaque review reference comes from the portal. Willow Court uses UTC dates.
"""

from dataclasses import dataclass
from datetime import datetime, timezone
from threading import Lock
from typing import Callable
from uuid import uuid4
from weakref import WeakKeyDictionary

from .accounts import PortalAccounts, PortalSession, _instant
from .facility_calendar import CalendarVisit, FacilityCalendar
from .roster import FacilityRoster


_UNAVAILABLE = "Refresh the recurring visit preview."


@dataclass(frozen=True, slots=True, repr=False)
class _Review:
    token: str
    selection: str
    grant_id: str
    visits: tuple[CalendarVisit, ...]


class SeriesReview:
    def __init__(self, store: PortalAccounts, roster: FacilityRoster, *,
                 clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc)):
        self._store = store
        self._roster = roster
        self._clock = clock
        self._lock = Lock()
        self._latest: WeakKeyDictionary[PortalSession, object] = WeakKeyDictionary()

    def _validate(self, session, selection, visits) -> str:
        if type(visits) is not tuple or not visits:
            raise ValueError("Provide a nonempty tuple of available visits.")
        calendar = FacilityCalendar(self._store, self._roster, lambda: visits)
        rows = calendar.entries(session, selection)
        # The calendar filters unauthorized rows. A series must pass as a whole.
        if len(rows) != len(visits):
            raise PermissionError(_UNAVAILABLE)
        if len({(v.resident, v.service_start) for v in rows}) != 1:
            raise ValueError("Review one resident and admission at a time.")
        if any(a.start.date() == b.start.date() or a.end > b.start for a, b in zip(rows, rows[1:])):
            raise ValueError("Choose distinct dates without overlapping visits.")
        grant = session.require(selection, "schedule")
        now = _instant(self._clock())
        if rows[0].start < now or (grant.expires_at is not None and rows[-1].end > grant.expires_at):
            raise PermissionError(_UNAVAILABLE)
        return grant.id

    def prepare(self, session: PortalSession, selection: str, visits: tuple[CalendarVisit, ...]) -> str:
        """A newer attempt supersedes both issued reviews and slow outstanding refreshes."""
        if not isinstance(session, PortalSession) or session._store is not self._store:
            raise PermissionError(_UNAVAILABLE)
        pending = object()
        with self._lock:
            self._latest[session] = pending
        grant_id = self._validate(session, selection, visits)
        review = _Review(uuid4().hex, selection, grant_id, visits)
        with self._lock:
            if self._latest.get(session) is not pending:
                raise PermissionError(_UNAVAILABLE)
            self._latest[session] = review
        return review.token

    def resolve(self, session: PortalSession, selection: str, token: str,
                visits: tuple[CalendarVisit, ...]) -> tuple[CalendarVisit, ...]:
        """Return only the freshly verified, unchanged tuple for the original selection."""
        if not isinstance(session, PortalSession) or type(token) is not str:
            raise PermissionError(_UNAVAILABLE)
        with self._lock:
            review = self._latest.get(session)
        if not isinstance(review, _Review) or review.token != token or review.selection != selection:
            raise PermissionError(_UNAVAILABLE)
        try:
            grant_id = self._validate(session, selection, visits)
            if grant_id != review.grant_id or visits != review.visits:
                raise PermissionError(_UNAVAILABLE)
        except (PermissionError, ValueError):
            with self._lock:
                if self._latest.get(session) is review:
                    del self._latest[session]
            raise
        with self._lock:
            if self._latest.get(session) is not review:
                raise PermissionError(_UNAVAILABLE)
        return visits
