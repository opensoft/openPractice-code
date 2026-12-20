"""Review one replacement provider's complete UTC day without accepting a booking.

The scheduling adapter supplies the current proposal ID and exact replacement
visits on both calls. The portal receives only an opaque review token.
"""

from dataclasses import dataclass
from datetime import datetime, timezone
from threading import Lock
from typing import Callable
from uuid import uuid4
from weakref import WeakKeyDictionary

from .accounts import PortalAccounts, PortalSession, _instant, _references
from .facility_calendar import CalendarVisit, FacilityCalendar, _Preview
from .roster import FacilityRoster


_STALE = "Refresh the replacement provider proposal."


@dataclass(frozen=True, slots=True, repr=False)
class _Cover:
    reference: str
    preview: _Preview


def _validate_day(visits: tuple[CalendarVisit, ...]) -> None:
    first = visits[0]
    if any(v.provider != first.provider or v.start.date() != first.start.date()
           or v.end.date() != first.start.date() for v in visits):
        raise ValueError("Review one provider on a single UTC date.")
    if len({v.resident for v in visits}) != len(visits):
        raise ValueError("Each resident must appear once.")
    if any(a.end > b.start for a, b in zip(visits, visits[1:])):
        raise ValueError("Provide ordered visits without overlap.")


class CoverReview:
    def __init__(self, store: PortalAccounts, roster: FacilityRoster, *,
                 clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc)):
        self._store = store
        self._roster = roster
        self._clock = clock
        self._lock = Lock()
        self._latest: WeakKeyDictionary[PortalSession, tuple[str, _Cover | None]] = WeakKeyDictionary()

    def _checked(self, session, selection, reference, visits) -> _Cover:
        _references(reference)
        if type(visits) is not tuple or not visits:
            raise ValueError("Provide the full tuple of proposed visits.")
        calendar = FacilityCalendar(self._store, self._roster, lambda: visits)
        preview = calendar._snapshot(session, selection)
        # Never let calendar filtering turn a whole-day proposal into a partial one.
        if len(preview.rows) != len(visits):
            raise PermissionError(_STALE)
        _validate_day(visits)
        # Consult the current clock after the calendar read, then verify the
        # selected grant again before releasing the full proposal.
        now = _instant(self._clock())
        grant = session.require(selection, "schedule")
        if visits[0].start < now or (grant.expires_at is not None and visits[-1].end > grant.expires_at):
            raise PermissionError(_STALE)
        return _Cover(reference, preview)

    def prepare(self, session: PortalSession, selection: str, reference: str,
                visits: tuple[CalendarVisit, ...]) -> str:
        if not isinstance(session, PortalSession) or session._store is not self._store:
            raise PermissionError(_STALE)
        token = uuid4().hex
        with self._lock:
            self._latest[session] = (token, None)
        cover = self._checked(session, selection, reference, visits)
        with self._lock:
            if self._latest[session][0] != token:
                raise PermissionError(_STALE)
            self._latest[session] = (token, cover)
        return token

    def resolve(self, session: PortalSession, selection: str, token: str, reference: str,
                visits: tuple[CalendarVisit, ...]) -> tuple[CalendarVisit, ...]:
        """A failed or superseded check cannot restore an earlier review."""
        if not isinstance(session, PortalSession) or type(token) is not str:
            raise PermissionError(_STALE)
        with self._lock:
            saved = self._latest.get(session)
            if not saved or token != saved[0] or saved[1] is None:
                raise PermissionError(_STALE)
            # Invalidate before checking. A concurrent refresh takes priority.
            self._latest[session] = (token, None)
        current = self._checked(session, selection, reference, visits)
        with self._lock:
            if current != saved[1] or self._latest[session][0] != token:
                raise PermissionError(_STALE)
            self._latest[session] = saved
        return current.preview.rows
