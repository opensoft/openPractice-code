"""Single-site rounds preview for one date, with no calendar or staffing writes.

Supply prequalified, synthetic references. Clinicians have one exclusive block
each, with travel, setup, breaks and protected time reserved at the edges.
Supply only confirmed, qualified resource windows. All times are half-open
minute intervals on the same unambiguous day, using the same clock.
"""

from collections.abc import Iterable, Mapping
from dataclasses import KW_ONLY, dataclass

Interval = tuple[int, int]
Windows = tuple[Interval, ...]
_BEAM_WIDTH = 128


def _minutes(value: int, minimum: int = 0) -> None:
    if type(value) is not int or not minimum <= value <= 1440:
        raise ValueError("Expected whole minutes within one day.")


def _interval(start: int, end: int) -> None:
    _minutes(start)
    _minutes(end)
    if start >= end:
        raise ValueError("An interval must end after its start.")


def _reference(value: str) -> None:
    if not isinstance(value, str) or not value or value != value.strip():
        raise ValueError("Provide a nonempty reference without outer whitespace.")


def _unique(refs: Iterable[str]) -> tuple[str, ...]:
    if isinstance(refs, str):
        raise ValueError("Provide a collection of references.")
    values = tuple(refs)
    for value in values:
        _reference(value)
    if len(values) != len(set(values)):
        raise ValueError("Expected unique references.")
    return values


@dataclass(frozen=True)
class Clinician:
    provider: str
    start: int
    end: int
    before: int = 0
    after: int = 0
    _: KW_ONLY
    eligible: bool = True
    confirmed: bool = True
    transition: int = 0

    def __post_init__(self):
        _reference(self.provider)
        _interval(self.start, self.end)
        for value in (self.before, self.after, self.transition):
            _minutes(value)
        if type(self.eligible) is not bool or type(self.confirmed) is not bool:
            raise ValueError("Eligibility and confirmation must be explicit booleans.")

    @property
    def usable(self) -> int:
        return max(0, self.end - self.start - self.before - self.after)


@dataclass(frozen=True)
class Need:
    """Use a shared resident reference for distinct needs concerning the same person.

    An omitted resident defaults to the unique visit id. A provider list of
    None allows all eligible providers and an empty tuple allows none.
    """

    id: str
    minutes: int | None
    _: KW_ONLY
    resident: str | None = None
    providers: tuple[str, ...] | None = None
    resources: tuple[str, ...] = ()

    def __post_init__(self):
        _reference(self.id)
        if self.resident is None:
            object.__setattr__(self, "resident", self.id)
        else:
            _reference(self.resident)
        if self.minutes is not None:
            _minutes(self.minutes, 1)
        if self.providers is not None:
            object.__setattr__(self, "providers", _unique(self.providers))
        object.__setattr__(self, "resources", _unique(self.resources))


@dataclass(frozen=True)
class Assignment:
    id: str
    provider: str
    start: int
    end: int
    resources: tuple[str, ...]
    resident: str


Plan = tuple[Assignment, ...]


@dataclass(frozen=True)
class Preview:
    rostered: int
    eligible: int
    available: int
    capacity: dict[str, int]
    assignments: Plan
    pending: dict[str, str]

    @property
    def headcount(self) -> int:
        return len({a.provider for a in self.assignments})


def _windows(intervals: Iterable[Interval]) -> Windows:
    """Normalize contiguous confirmations for a single shared resource."""
    merged = []
    for start, end in sorted(intervals):
        _interval(start, end)
        if merged and start <= merged[-1][1]:
            merged[-1] = merged[-1][0], max(end, merged[-1][1])
        else:
            merged.append((start, end))
    return tuple(merged)


def _common_windows(need: Need, calendar: Mapping[str, Windows]) -> Windows:
    windows = ((0, 1440),)
    for resource in need.resources:
        windows = tuple(
            (max(a, c), min(b, d))
            for a, b in windows
            for c, d in calendar.get(resource, ())
            if a < d and c < b
        )
    return windows


def _conflicts(plan: Plan, clinician: Clinician, need: Need) -> list[Interval]:
    busy = []
    for slot in plan:
        if slot.provider == clinician.provider:
            busy.append((slot.start - clinician.transition, slot.end + clinician.transition))
        elif slot.resident == need.resident or not set(need.resources).isdisjoint(slot.resources):
            busy.append((slot.start, slot.end))
    return sorted(busy)


def _earliest(plan: Plan, clinician: Clinician, need: Need, windows: Windows) -> Assignment | None:
    busy = _conflicts(plan, clinician, need)
    for start, end in windows:
        cursor = max(start, clinician.start + clinician.before)
        limit = min(end, clinician.end - clinician.after)
        for left, right in busy:
            if cursor + need.minutes <= left:
                break
            cursor = max(cursor, right)
        if cursor + need.minutes <= limit:
            return Assignment(need.id, clinician.provider, cursor, cursor + need.minutes,
                              need.resources, need.resident)
    return None


def _extend(plans: list[Plan], clinicians: list[Clinician], need: Need, windows: Windows, cap: int):
    for plan in plans:
        used = {slot.provider for slot in plan}
        for clinician in clinicians:
            if len(used) >= cap and clinician.provider not in used:
                continue
            slot = _earliest(plan, clinician, need, windows)
            if slot is not None:
                yield plan + (slot,)


def _rank(plan: Plan, order: dict[str, int], preferred: Mapping[str, str]):
    changes = sum(a.id in preferred and a.provider != preferred[a.id] for a in plan) if preferred else 0
    sequence = tuple(order[a.provider] for a in plan)
    return changes, len(set(sequence)), sequence, tuple(a.start for a in plan)


def _advance(plans, eligible, need, calendar, limit, rank):
    if need.minutes is None:
        return plans, "Duration needs review"
    qualified = [c for c in eligible if need.providers is None or c.provider in need.providers]
    if not qualified:
        return plans, "No eligible provider for this visit"
    available = [c for c in qualified if c.confirmed]
    if not available:
        return plans, "No confirmed provider for this visit"
    windows = _common_windows(need, calendar)
    if not windows:
        return plans, "Required resources lack a common confirmed window"

    candidates = list(_extend(plans, available, need, windows, limit))
    if candidates:
        candidates.sort(key=rank)
        return candidates[:_BEAM_WIDTH], None
    if limit < len(eligible) and any(_extend(plans, available, need, windows, len(eligible))):
        return plans, "Provider cap reached"
    if need.resources:
        return plans, "No simultaneous provider and resource interval found"
    return plans, "No contiguous provider time found"


def preview(clinicians: Iterable[Clinician], needs: Iterable[Need], *, cap: int | None = None,
            resources: Mapping[str, Windows] | None = None,
            preferred: Mapping[str, str] | None = None) -> Preview:
    """Compare up to 128 partial plans per visit, preserving request priority.

    Each branch tries the earliest feasible gap for each qualified clinician.
    Prefer retaining the supplied visit-to-clinician assignments, then fewer
    providers, then roster order. Preferences never grant eligibility.
    This bounded search does not prove optimality. Capacity is before the
    distinct-provider cap, transitions and resource conflicts. A missing
    resource has no confirmed availability.
    """
    roster, requests = tuple(clinicians), tuple(needs)
    providers = _unique(c.provider for c in roster)
    _unique(n.id for n in requests)
    if cap is not None and (type(cap) is not int or cap < 0):
        raise ValueError("Provider cap must be a nonnegative whole number.")
    calendar = {ref: _windows(spans) for ref, spans in (resources or {}).items()}
    if not set(providers).isdisjoint(_unique(calendar)):
        raise ValueError("A clinician cannot also be a resource in this preview.")
    eligible = [c for c in roster if c.eligible]
    capacity = {c.provider: c.usable for c in eligible if c.confirmed}
    limit = len(capacity) if cap is None else cap
    order = {provider: index for index, provider in enumerate(providers)}
    preferences = dict(preferred or {})

    def rank(plan):
        return _rank(plan, order, preferences)

    plans = [()]
    pending = {}
    for need in requests:
        plans, reason = _advance(plans, eligible, need, calendar, limit, rank)
        if reason:
            pending[need.id] = reason
    return Preview(len(roster), len(eligible), len(capacity), capacity, plans[0], pending)
