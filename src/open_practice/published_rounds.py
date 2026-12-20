"""One synthetic published rounds window shared by all authorized shifts.

The practice adapter supplies trusted requests and the approved patient minutes
after travel and overhead. It checks current facility access and service for the
entire local window on every authorization call. No calendar or queue I/O.
"""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from threading import Lock

from .group_scheduling import Need, Segment, _references


_CHANGED = "The service period changed. Refresh the roster."


@dataclass(frozen=True, slots=True)
class Receipt:
    need: Need
    service_start: datetime
    start: int | None
    end: int | None
    status: str
    reason: str


class RoundBook:
    """An in-memory ledger for one practice, site and confirmed segment.

    The authorization callback returns the current admission instant or None.
    It must not call back into the ledger while a reservation is in progress.
    """

    def __init__(
        self, practice: str, site: str, segment: Segment, *,
        authorize: Callable[[str, str, str, str], datetime | None],
    ):
        _references(practice, site)
        if type(segment) is not Segment or not segment.confirmed or segment.mode not in ("fixed", "flexible"):
            raise ValueError("Choose a confirmed fixed or flexible rounds window.")
        self._practice = practice
        self._site = site
        self._segment = segment
        self._authorize = authorize
        self._lock = Lock()
        self._cursor = segment.start
        self._receipts: dict[tuple[datetime, str, str], Receipt] = {}
        self._requests: dict[tuple[str, str], Receipt] = {}

    @property
    def segment(self) -> Segment:
        return self._segment

    @property
    def remaining(self) -> int:
        with self._lock:
            return self.segment.start + self.segment.minutes - self._cursor

    @property
    def receipts(self) -> tuple[Receipt, ...]:
        """Internal history only. The adapter must filter for current access and admission."""
        with self._lock:
            return tuple(self._receipts.values())

    def _admission(self, actor: str, patient: str) -> datetime:
        start = self._authorize(actor, self._practice, self._site, patient)
        if not isinstance(start, datetime) or start.utcoffset() is None:
            raise PermissionError("Current access and service must cover this window.")
        return start.astimezone(timezone.utc)

    def _propose(self, need: Need, admission: datetime, prior: Receipt | None) -> Receipt:
        if prior is not None:
            if prior.service_start != admission:
                raise PermissionError(_CHANGED)
            if prior.need != need:
                raise ValueError("Conflicting request details require review.")
            return prior
        if need.minutes is None:
            return Receipt(need, admission, None, None, "requested", "Visit duration needs review.")
        end = self._cursor + need.minutes
        if end > self.segment.start + self.segment.minutes:
            return Receipt(need, admission, None, None, "requested", "Additional capacity needs approval.")
        return Receipt(need, admission, self._cursor, end, "booked", "Reserved within published hours.")

    def reserve(self, actor: str, need: Need, key: str, *,
                expected_service_start: datetime | None = None) -> Receipt:
        """Book or request one visit. Recheck the admission even for a retry."""
        _references(actor, key)
        if type(need) is not Need:
            raise ValueError("Choose a validated resident request.")
        with self._lock:
            admitted = self._admission(actor, need.patient)
            if expected_service_start is not None and admitted != expected_service_start:
                raise PermissionError(_CHANGED)
            if need.day not in (None, self.segment.day) or need.provider not in (None, self.segment.provider):
                raise ValueError("Choose a window matching the requested date and provider.")
            request = (actor, key)
            # This ledger fixes the occurrence date. A return to the site starts a new period.
            identity = (admitted, need.patient, need.reference)
            prior = self._requests.get(request) or self._receipts.get(identity)
            receipt = self._propose(need, admitted, prior)
            if self._admission(actor, need.patient) != admitted:
                raise PermissionError(_CHANGED)
            if prior is None:
                self._receipts[identity] = receipt
                if receipt.end is not None:
                    self._cursor = receipt.end
            self._requests[request] = receipt
            return receipt
