"""Read-only, synthetic cover for a single clinician's standing visits.

The caller supplies all current reservations for one site, service and day,
and the other commitments for each permitted substitute. No visit is moved.
"""

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date

from .group_scheduling import Need, Segment, _interval
from .relief_coverage import Candidate, compare
from .rounds_eligibility import Credential, _day, _references
from .rounds_travel import Capacity, Drive
from .standing_book import Reservation


@dataclass(frozen=True, slots=True)
class Option:
    provider: str
    segment: Segment | None
    travel: Capacity | None
    reason: str


@dataclass(frozen=True, slots=True)
class SplitOption:
    """One net provider window per chronological visit, with both round trips counted once."""

    segments: tuple[Segment, ...]
    driving: int


def _ordered(originals: tuple[Reservation, ...]) -> tuple[Reservation, ...]:
    if not originals or any(type(r) is not Reservation or type(r.need) is not Need for r in originals):
        raise ValueError("Supply the original standing reservations.")
    first = originals[0]
    _day(first.need.day)
    _references(first.provider)
    previous_end = 0
    visits = tuple(sorted(originals, key=lambda r: r.start))
    for visit in visits:
        if visit.need.day != first.need.day or visit.provider != first.provider:
            raise ValueError("Select one clinician and date.")
        _interval(visit.start, visit.end)
        if visit.start < previous_end or visit.end - visit.start != visit.need.minutes:
            raise ValueError("Supply nonoverlapping reservations with matching durations.")
        previous_end = visit.end
    return visits


def _blocked(roster: dict[str, Candidate], day: date, busy: Iterable[Segment]) -> set[str]:
    # Check the whole trip, including setup, gaps and the final buffer.
    blocked = set()
    for work in busy:
        trip = roster.get(work.provider)
        if trip is None or work.day != day or not work.minutes:
            continue
        if work.start < trip.start + trip.block.minutes and trip.start < work.start + work.minutes:
            blocked.add(work.provider)
    return blocked


def _trips(practice, site, service, visits, candidates, credentials, estimates, *,
           setup, leave, busy, whole_day) -> Iterable[Option]:
    """Rank eligible trips once, before matching them to the original visit times."""
    first = visits[0]
    roster = {}
    for candidate in candidates:
        provider = candidate.block.provider
        if provider == first.provider:
            continue
        if provider in roster:
            raise ValueError("Supply one candidate per substitute provider.")
        roster[provider] = candidate

    # Without new requests the comparison ranks by drive alone.
    options = compare(practice, site, first.need.day, service, roster.values(), (),
                      credentials, estimates, setup=setup, leave=leave)
    blocked = _blocked(roster, first.need.day, busy)
    restricted = any(r.need.provider is not None for r in visits)
    for option in options:
        provider = option.provider
        if option.segment is None:
            yield Option(provider, None, None, option.reason)
        elif restricted:
            yield Option(provider, None, None, "A visit requires a specific provider.")
        elif whole_day and not (_fits(option.segment, first) and _fits(option.segment, visits[-1])):
            yield Option(provider, None, None, "Cannot keep every original visit time.")
        elif provider in blocked:
            yield Option(provider, None, None, "Another commitment overlaps the rounds block.")
        else:
            yield Option(provider, option.segment, option.travel, "")


def _fits(segment: Segment, visit: Reservation) -> bool:
    return segment.start <= visit.start and visit.end <= segment.start + segment.minutes


def compare_cover(practice: str, site: str, service: str, originals: tuple[Reservation, ...],
                  candidates: Iterable[Candidate], credentials: Iterable[Credential],
                  estimates: Iterable[Drive], *, setup: int = 5,
                  leave: Iterable[tuple[str, date]] = (), busy: Iterable[Segment] = ()) -> tuple[Option, ...]:
    """Rank complete substitutes by driving time, then show unavailable alternatives.

    Omit the original clinician. Use one block per substitute so a provider
    selection identifies a single trip. Keep roster order for equal drives.
    """
    visits = _ordered(originals)
    trips = _trips(practice, site, service, visits, candidates, credentials, estimates,
                   setup=setup, leave=leave, busy=busy, whole_day=True)
    return tuple(sorted(trips, key=lambda option: option.segment is None))


def _best_runs(trips: tuple[Option, ...], visits: tuple[Reservation, ...]) -> dict[int, tuple[Segment, int]]:
    """Cheapest trip for each group length from one end of the day.

    A continuous window covering both endpoints also covers every visit
    between them. In drive order, each extra group length is filled just once.
    """
    best = {}
    for trip in trips:
        if trip.segment is None or not _fits(trip.segment, visits[0]):
            continue
        driving = trip.travel.outbound + trip.travel.inbound
        while len(best) < len(visits) and _fits(trip.segment, visits[len(best)]):
            best[len(best) + 1] = trip.segment, driving
    return best


def best_split_cover(practice: str, site: str, service: str, originals: tuple[Reservation, ...],
                     candidates: Iterable[Candidate], credentials: Iterable[Credential],
                     estimates: Iterable[Drive], *, cap: int = 2, setup: int = 5,
                     leave: Iterable[tuple[str, date]] = (), busy: Iterable[Segment] = ()) -> SplitOption | None:
    """Find a complete two-provider fallback with a single handoff and no moved visits.

    Minimize total driving, preferring the earliest handoff on ties and roster
    order for equally short trips. A single eligible substitute takes priority.
    """
    visits = _ordered(originals)
    if type(cap) is not int:
        raise ValueError("Supply a whole-number provider cap.")
    if cap < 2 or len(visits) < 2:
        return None
    trips = tuple(_trips(practice, site, service, visits, candidates, credentials, estimates,
                         setup=setup, leave=leave, busy=busy, whole_day=False))
    first = _best_runs(trips, visits)
    if not first or len(visits) in first:
        return None
    # No provider can appear on both sides: that trip would cover the whole day.
    last = _best_runs(trips, visits[::-1])
    splits = (n for n in first if len(visits) - n in last)

    def driving(n: int) -> int:
        return first[n][1] + last[len(visits) - n][1]

    split = min(splits, key=driving, default=None)
    if split is None:
        return None
    count = len(visits) - split
    return SplitOption((first[split][0],) * split + (last[count][0],) * count, driving(split))
