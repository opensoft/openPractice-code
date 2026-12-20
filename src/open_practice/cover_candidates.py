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


def _validate(originals: tuple[Reservation, ...]) -> None:
    if not originals or any(type(r) is not Reservation or type(r.need) is not Need for r in originals):
        raise ValueError("Supply the original standing reservations.")
    first = originals[0]
    _day(first.need.day)
    _references(first.provider)
    previous_end = 0
    for visit in sorted(originals, key=lambda r: r.start):
        if visit.need.day != first.need.day or visit.provider != first.provider:
            raise ValueError("Select one clinician and date.")
        _interval(visit.start, visit.end)
        if visit.start < previous_end or visit.end - visit.start != visit.need.minutes:
            raise ValueError("Supply nonoverlapping reservations with matching durations.")
        previous_end = visit.end


def _conflict(segment: Segment, candidate: Candidate, visits: tuple[Reservation, ...],
              busy: tuple[Segment, ...]) -> str:
    if any(r.need.provider not in (None, segment.provider) for r in visits):
        return "A visit requires another provider."
    if any(r.start < segment.start or r.end > segment.start + segment.minutes for r in visits):
        return "Cannot keep every original visit time."
    # The whole trip must be clear, even during setup, a gap or the final buffer.
    end = candidate.start + candidate.block.minutes
    if any(s.day == segment.day and s.provider == segment.provider and s.minutes
           and s.start < end and candidate.start < s.start + s.minutes for s in busy):
        return "Another commitment overlaps the rounds block."
    return ""


def compare_cover(practice: str, site: str, service: str, originals: tuple[Reservation, ...],
                  candidates: Iterable[Candidate], credentials: Iterable[Credential],
                  estimates: Iterable[Drive], *, setup: int = 5,
                  leave: Iterable[tuple[str, date]] = (), busy: Iterable[Segment] = ()) -> tuple[Option, ...]:
    """Rank complete substitutes by driving time, then show unavailable alternatives.

    Omit the original clinician. Use one block per substitute so a provider
    selection identifies a single trip. Keep roster order for equal drives.
    """
    _validate(originals)
    first = originals[0]
    roster = {}
    for candidate in candidates:
        provider = candidate.block.provider
        if provider == first.provider:
            continue
        if provider in roster:
            raise ValueError("Supply one candidate per substitute provider.")
        roster[provider] = candidate

    # Without requests the comparison ranks by drive alone. Check actual
    # reservation boundaries below instead of packing visits into spare time.
    options = compare(practice, site, first.need.day, service, roster.values(), (),
                      credentials, estimates, setup=setup, leave=leave)
    commitments = tuple(busy)
    available, unavailable = [], []
    for option in options:
        provider, segment = option.provider, option.segment
        reason = option.reason
        if segment is not None:
            reason = _conflict(segment, roster[provider], originals, commitments)
        if reason:
            unavailable.append(Option(provider, None, None, reason))
        else:
            available.append(Option(provider, segment, option.travel, ""))
    return tuple(available + unavailable)
