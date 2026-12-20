"""Read-only review of proposed rounds in one selected facility context.

Only the trusted scheduling adapter receives the proposal reference. Resolution
does not accept an offer, reserve capacity, issue a document or move money.
"""

from dataclasses import dataclass
from datetime import datetime
from threading import Lock
from typing import Callable, Mapping
from uuid import uuid4
from weakref import WeakKeyDictionary

from .accounts import PortalAccounts, PortalSession, _instant, _references
from .facility_calendar import CalendarVisit, FacilityCalendar
from .roster import FacilityRoster


_UNAVAILABLE = "This proposal is unavailable. Refresh the facility calendar."


@dataclass(frozen=True, slots=True)
class Listing:
    visit: CalendarVisit
    token: str


@dataclass(frozen=True, slots=True, repr=False)
class _Offer:
    grant_id: str
    selection: str
    reference: str
    visit: CalendarVisit


class FacilityOffers:
    def __init__(self, store: PortalAccounts, roster: FacilityRoster,
                 read: Callable[[], Mapping[str, CalendarVisit]], *, clock: Callable[[], datetime]):
        self._store = store
        self._roster = roster
        self._read = read
        self._clock = clock
        self._lock = Lock()
        self._tokens: WeakKeyDictionary[PortalSession, dict[str, _Offer]] = WeakKeyDictionary()
        self._refreshes: WeakKeyDictionary[PortalSession, object] = WeakKeyDictionary()

    def _visible(self, session, selection) -> dict[CalendarVisit, list[str]]:
        proposals = {}

        def snapshot():
            # The calendar invokes this only after checking the selected membership.
            source = self._read()
            if not isinstance(source, Mapping):
                raise ValueError("Expected a proposal mapping.")
            proposals.update(source)
            _references(*proposals)
            return proposals.values()

        calendar = FacilityCalendar(self._store, self._roster, snapshot)
        rows = calendar.entries(session, selection)
        # Different outstanding needs may have identical public projections.
        visible = {visit: [] for visit in rows}
        for reference, visit in proposals.items():
            if visit in visible:
                visible[visit].append(reference)
        return visible

    def _refresh(self, session, selection) -> dict[str, _Offer]:
        # Keep external reads outside the lock. A slower read must never
        # replace tokens issued by a newer refresh in the same session.
        refresh = object()
        with self._lock:
            self._refreshes[session] = refresh
        visible = self._visible(session, selection)
        with self._lock:
            if self._refreshes[session] is not refresh:
                raise PermissionError(_UNAVAILABLE)
            now = _instant(self._clock())
            grant = session.require(selection, "schedule")
            prior = {offer: token for token, offer in self._tokens.get(session, {}).items()}
            current = {}
            for visit, references in visible.items():
                if visit.start < now or (grant.expires_at is not None and visit.end > grant.expires_at):
                    continue
                for reference in sorted(references):
                    offer = _Offer(grant.id, selection, reference, visit)
                    token = prior.get(offer) or uuid4().hex
                    current[token] = offer
            # At most one token per current visible proposal in a live session.
            self._tokens[session] = current
            return current

    def listings(self, session: PortalSession, selection: str) -> tuple[Listing, ...]:
        current = self._refresh(session, selection)
        return tuple(Listing(offer.visit, token) for token, offer in current.items())

    def resolve(self, session: PortalSession, selection: str, token: str) -> str:
        """Return the original internal reference only for a still-current offer."""
        with self._lock:
            original = self._tokens.get(session, {}).get(token)
        if original is None or original.selection != selection:
            raise PermissionError(_UNAVAILABLE)
        current = self._refresh(session, selection)
        if current.get(token) != original:
            raise PermissionError(_UNAVAILABLE)
        return original.reference
