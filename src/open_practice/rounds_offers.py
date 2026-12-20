"""Synthetic holds on one site's later, separately confirmed rounds window.

The trusted adapter checks current actor scope, admission, eligibility, request
and duration against the entire segment. It must not re-enter this book during
authorization. No calendar or demand queue is changed outside this instance.
"""

from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from threading import Lock
from uuid import uuid4

from .group_scheduling import Need, Segment, _references


_DENIED = "This offer is unavailable. Refresh the current requests."
_RESPONSES = {"accept": "accepted", "decline": "declined"}


@dataclass(frozen=True, slots=True)
class Offer:
    reference: str
    need: Need
    service_start: datetime
    start: int
    end: int
    status: str = "proposed"


class OfferBook:
    """One shared book per confirmed segment. Only a decline releases a hold."""

    def __init__(
        self, segment: Segment, *, authorize: Callable[[str, str, Need, datetime], bool],
    ):
        if type(segment) is not Segment or not segment.confirmed:
            raise ValueError("Confirm the provider window before proposing visits.")
        self._segment = segment
        self._authorize = authorize
        self._lock = Lock()
        self._offers: dict[str, Offer] = {}
        self._requests: dict[tuple[str, str], str] = {}

    @property
    def segment(self) -> Segment:
        return self._segment

    @property
    def offers(self) -> tuple[Offer, ...]:
        """Trusted history only. Filter by access and current admission before display."""
        with self._lock:
            return tuple(self._offers.values())

    @property
    def remaining(self) -> int:
        """Unallocated minutes across all gaps, which may be disjoint."""
        return self.segment.minutes - sum(o.end - o.start for o in self.offers if o.status != "declined")

    def _require(self, actor: str, action: str, need: Need, admitted: datetime) -> None:
        if self._authorize(actor, action, need, admitted) is not True:
            raise PermissionError(_DENIED)

    def _slot(self, minutes: int) -> int:
        cursor = self.segment.start
        held = (o for o in self._offers.values() if o.status != "declined")
        for offer in sorted(held, key=lambda o: o.start):
            if cursor + minutes <= offer.start:
                return cursor
            cursor = offer.end
        if cursor + minutes > self.segment.start + self.segment.minutes:
            raise ValueError("No contiguous slot fits this request.")
        return cursor

    def _prior(self, request: tuple[str, str], need: Need, admitted: datetime) -> Offer | None:
        if request in self._requests:
            return self._offers[self._requests[request]]
        # A second shift can propose the same need. A declined offer stays in
        # history, but a fresh request key can create a new hold.
        for offer in self._offers.values():
            if (offer.status != "declined" and offer.service_start == admitted
                    and offer.need.patient == need.patient and offer.need.reference == need.reference):
                return offer
        return None

    def propose(self, actor: str, need: Need, service_start: datetime, key: str) -> Offer:
        """Place one hold, or replay the same proposal with its current decision."""
        _references(actor, key)
        if type(need) is not Need or need.minutes is None:
            raise ValueError("Supply a known visit duration.")
        if not isinstance(service_start, datetime) or service_start.utcoffset() is None:
            raise ValueError("Supply an admission time with a time zone.")
        if need.provider not in (None, self.segment.provider) or need.day not in (None, self.segment.day):
            raise ValueError("Choose a window matching the requested provider and date.")
        admitted = service_start.astimezone(timezone.utc)
        request = (actor, key)
        with self._lock:
            self._require(actor, "propose", need, admitted)
            offer = self._prior(request, need, admitted)
            if offer is None:
                start = self._slot(need.minutes)
                offer = Offer(uuid4().hex, need, admitted, start, start + need.minutes)
            elif offer.need != need or offer.service_start != admitted:
                raise ValueError("This request has different terms. Refresh before proposing.")
            self._require(actor, "propose", need, admitted)
            self._offers[offer.reference] = offer
            self._requests[request] = offer.reference
            return offer

    def respond(self, actor: str, reference: str, action: str) -> Offer:
        """Only the exact current offer can transition. An identical retry is safe."""
        _references(actor, reference, action)
        if action not in _RESPONSES:
            raise ValueError("Choose accept or decline.")
        with self._lock:
            offer = self._offers.get(reference)
            if offer is None:
                raise PermissionError(_DENIED)
            self._require(actor, action, offer.need, offer.service_start)
            target = _RESPONSES[action]
            if offer.status not in ("proposed", target):
                raise ValueError("This offer has already been decided.")
            updated = replace(offer, status=target) if offer.status == "proposed" else offer
            self._require(actor, action, offer.need, offer.service_start)
            self._offers[reference] = updated
            return self._offers[reference]
