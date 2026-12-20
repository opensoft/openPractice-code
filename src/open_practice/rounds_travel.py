"""Dated, single-site travel allowances for a synthetic rounds block.

All times use one unambiguous local day, in minutes after midnight. The
caller supplies permitted opaque endpoints, using 'home' for a private home,
and only reviewed fallback estimates. No routing service or calendar writes.
"""

from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import date

from .rounds_simulator import Block


@dataclass(frozen=True)
class Drive:
    """One directed allowance for departures in [start, end)."""

    origin: str = field(repr=False)
    destination: str = field(repr=False)
    day: date
    start: int
    end: int
    minutes: int
    fallback: bool = False

    def __post_init__(self):
        for ref in (self.origin, self.destination):
            if not isinstance(ref, str) or not ref or ref != ref.strip():
                raise ValueError("Supply nonempty endpoint references without outer whitespace.")
        if type(self.day) is not date or type(self.fallback) is not bool:
            raise ValueError("Supply a local date and explicit estimate status.")
        if any(type(value) is not int for value in (self.start, self.end, self.minutes)):
            raise ValueError("Supply whole minutes.")
        if not 0 <= self.start < self.end <= 1440 or self.minutes < 0:
            raise ValueError("Invalid departure interval or travel duration.")


@dataclass(frozen=True)
class Capacity:
    start: int
    minutes: int
    outbound: int
    inbound: int
    return_at: int
    fallback: bool


def _leg(estimates: tuple[Drive, ...], origin: str, destination: str, day: date) -> list[Drive]:
    matching = (d for d in estimates if (d.origin, d.destination, d.day) == (origin, destination, day))
    # Prefer ordinary estimates. For overlapping windows of the same kind,
    # reserve the longer allowance regardless of input order.
    return sorted(matching, key=lambda d: (d.fallback, -d.minutes))


def _at(leg: list[Drive], departure: int) -> Drive | None:
    return next((d for d in leg if d.start <= departure < d.end), None)


def _return_capacity(first: int, deadline: int, outbound: int, fallback: bool,
                     inbound: list[Drive]) -> Capacity | None:
    # Keep the longest contiguous prefix with a verified departure at every
    # minute. Include an immediate return and the final possible departure.
    last, peak = first, 0
    for departure in range(first, deadline + 1):
        estimate = _at(inbound, departure)
        if estimate is None or departure + max(peak, estimate.minutes) > deadline:
            break
        last, peak = departure, max(peak, estimate.minutes)
        fallback = fallback or estimate.fallback
    if last <= first:
        return None
    return Capacity(first, last - first, outbound, peak, last + peak, fallback)


def capacity(block: Block, site: str, day: date, start: int, setup: int,
             estimates: Iterable[Drive], *, home_allowed: bool) -> Capacity | None:
    """Return the verified on-site budget before any between-visit transitions.

    The return time reserves the largest drive across all possible departures,
    leaving the protected buffer untouched. Unknown legs never count as free.
    """
    if type(day) is not date or type(start) is not int or type(setup) is not int:
        return None
    if start < 0 or setup < 0 or start + block.minutes > 1440:
        return None
    if site not in block.eligible_sites:
        return None
    if home_allowed is not True and "home" in (block.start, block.end):
        return None

    snapshot = tuple(estimates)
    driving, fallback = 0, False
    if block.start != site:
        outbound = _at(_leg(snapshot, block.start, site, day), start)
        if outbound is None:
            return None
        driving, fallback = outbound.minutes, outbound.fallback
    first = start + driving + setup
    deadline = start + block.minutes - block.buffer
    if first >= deadline:
        return None
    if site == block.end:
        return Capacity(first, deadline - first, driving, 0, deadline, fallback)
    inbound = _leg(snapshot, site, block.end, day)
    return _return_capacity(first, deadline, driving, fallback, inbound)
