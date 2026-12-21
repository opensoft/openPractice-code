"""Synthetic availability for a trusted list of confirmed facility visits.

The adapter supplies the confirmed day, serializes readiness and round changes,
and independently authorizes staff.
No readiness change alters a booking, starts a visit or grants chart access.
"""

from collections import Counter, defaultdict
from dataclasses import dataclass, field
from threading import Lock
from typing import Callable, Iterable
from uuid import uuid4
from weakref import WeakKeyDictionary

from .accounts import PortalAccounts, PortalSession, _instant
from .facility_calendar import CalendarVisit, FacilityCalendar
from .roster import FacilityRoster


_STALE = "Refresh the confirmed visit list."
_EDITABLE = ("waiting", "skipped")
_OUTCOMES = ("seen", "queued", "rebooked", "held")


def _public_progress(value: str) -> str:
    if type(value) is not str or value not in (*_EDITABLE, "in_contact", "wrapped", *_OUTCOMES):
        raise PermissionError(_STALE)
    return "seen" if value == "wrapped" else value


@dataclass(frozen=True, slots=True)
class Entry:
    visit: CalendarVisit
    ready: bool | None
    token: str | None
    progress: str = "waiting"


@dataclass(slots=True)
class _State:
    """Each new answer replaces this object, retiring every prior editor's token."""

    ready: bool | None = None
    progress: str = "waiting"
    editors: WeakKeyDictionary = field(default_factory=WeakKeyDictionary)

    def entry(self, visit, session, selection):
        if self.progress not in _EDITABLE:
            return Entry(visit, self.ready, None, self.progress)
        editor = self.editors.get(session)
        if editor is None or editor[0] != selection:
            editor = self.editors[session] = (selection, uuid4().hex)
        return Entry(visit, self.ready, editor[1], self.progress)


class VisitReadiness:
    def __init__(self, store: PortalAccounts, roster: FacilityRoster,
                 read: Callable[[], Iterable[CalendarVisit]], *,
                 progress: Callable[[CalendarVisit], str] | None = None):
        self._store, self._roster, self._read = store, roster, read
        self._progress = progress
        self._lock = Lock()
        self._states: dict[CalendarVisit, _State] = defaultdict(_State)
        self._refreshes: WeakKeyDictionary[PortalSession, object] = WeakKeyDictionary()

    def _visible(self, session, selection):
        if not isinstance(session, PortalSession) or session._store is not self._store:
            raise PermissionError(_STALE)
        session.require(selection, "coordinate")
        refresh = object()
        with self._lock:
            self._refreshes[session] = refresh
            prior = dict(self._states)
        calendar = FacilityCalendar(self._store, self._roster, self._read)
        rows = calendar.entries(session, selection)
        if len(set(rows)) != len(rows):
            raise ValueError("A confirmed appointment must be identifiable uniquely.")
        if self._progress is None:
            return refresh, prior, dict.fromkeys(rows, "waiting")
        # The round may itself read statuses(). Never hold either lock here.
        progress = {v: _public_progress(self._progress(v)) for v in rows}
        if rows != calendar.entries(session, selection):
            raise PermissionError(_STALE)
        return refresh, prior, progress

    def _recheck(self, session, selection, refresh, prior, progress):
        if self._refreshes.get(session) is not refresh:
            raise PermissionError(_STALE)
        grant = session.require(selection, "coordinate")
        scope = grant.practice, grant.subject, grant.site
        # An older read must not erase another coordinator's more recent answer.
        for visit in prior.keys() - progress.keys():
            if ((visit.practice, visit.organization, visit.site) == scope
                    and self._states.get(visit) is prior[visit]):
                del self._states[visit]
        for visit, current in progress.items():
            state = self._states[visit]
            if current != state.progress:
                state.editors.clear()
                state.progress = current

    def entries(self, session: PortalSession, selection: str) -> tuple[Entry, ...]:
        refresh, prior, progress = self._visible(session, selection)
        with self._lock:
            self._recheck(session, selection, refresh, prior, progress)
            return tuple(self._states[v].entry(v, session, selection) for v in progress)

    def outcomes(self, session: PortalSession, selection: str) -> dict[CalendarVisit, str]:
        """Only terminal scheduling outcomes, without creating readiness edit tokens."""
        refresh, prior, progress = self._visible(session, selection)
        with self._lock:
            self._recheck(session, selection, refresh, prior, progress)
            return {visit: stage for visit, stage in progress.items() if stage in _OUTCOMES}

    def set_ready(self, session: PortalSession, selection: str, token: str, ready: bool) -> None:
        if type(ready) is not bool or type(token) is not str:
            raise ValueError("Supply an edit token and an explicit availability flag.")
        refresh, prior, progress = self._visible(session, selection)
        with self._lock:
            self._recheck(session, selection, refresh, prior, progress)
            for visit, current in progress.items():
                state = self._states[visit]
                if current in _EDITABLE and state.editors.get(session) == (selection, token):
                    self._states[visit] = _State(ready, current)
                    return
            raise PermissionError(_STALE)

    def reconcile(self) -> None:
        """Retire observed holds using the trusted complete list, even outside the board."""
        with self._lock:
            prior = dict(self._states)
        if not prior:
            return
        confirmed = set(self._read())
        with self._lock:
            for visit in prior.keys() - confirmed:
                if self._states.get(visit) is prior[visit]:
                    del self._states[visit]

    def status(self, visit: CalendarVisit) -> bool | None:
        return self.statuses((visit,))[visit]

    def statuses(self, visits: Iterable[CalendarVisit]) -> dict[CalendarVisit, bool | None]:
        """Trusted staff adapter only. Check the requested board against one confirmed list."""
        requested = tuple(visits)
        if any(type(v) is not CalendarVisit for v in requested):
            raise ValueError("Expected calendar visits.")
        with self._lock:
            prior = {v: self._states.get(v) for v in requested}
        confirmed = Counter(self._read())
        answers = {}
        with self._lock, self._roster._lock:
            now = _instant(self._roster._clock())
            for visit in requested:
                period = self._roster._current(visit.practice, visit.organization, visit.site,
                                               visit.resident, now)
                if confirmed[visit] != 1 or not visit.within(period):
                    if self._states.get(visit) is prior[visit]:
                        self._states.pop(visit, None)
                    answers[visit] = None
                    continue
                state = self._states.get(visit)
                answers[visit] = state.ready if state else None
        return answers
