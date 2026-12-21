"""Synthetic, practice-local history for future rounds estimates only.

Trusted staff supply comparable groups: contact by patient and visit type,
travel by ordered endpoints and weekday/time bucket, setup by facility.
Use a stable observation ID for shared time. This in-memory exercise has
no calendar, clinical, payroll or location service connection.
"""

from collections.abc import Mapping
from dataclasses import KW_ONLY, dataclass, field, replace
from datetime import datetime, timezone
from threading import Lock
from types import MappingProxyType

from .rounds_simulator import learned_minutes


Key = tuple[str, ...]
_SERIES = {"contact": 3, "travel": 4, "setup": 2}
_OTHER = {"charting", "transition", "interruption", "gap", "wrapup"}


def _reference(ref: str) -> None:
    if not isinstance(ref, str) or not ref or ref != ref.strip():
        raise ValueError("Supply a nonempty reference without surrounding whitespace.")


def _validate(key: Key, *, observation: bool = False) -> None:
    if not isinstance(key, tuple) or not key:
        raise ValueError("Supply a timing group.")
    for ref in key:
        _reference(ref)
    if observation and key[0] in _OTHER and len(key) == 2:
        return
    if _SERIES.get(key[0]) != len(key):
        raise ValueError("Expected contact, directional travel or site setup.")


def _utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if not isinstance(value, datetime) or value.utcoffset() is None:
        raise ValueError("Supply a timestamp with a time zone.")
    instant = value.astimezone(timezone.utc)
    if instant.second or instant.microsecond:
        raise ValueError("Supply whole-minute timestamps.")
    return instant


def _minutes(start: datetime | None, end: datetime | None) -> int | None:
    if start is None or end is None or end <= start:
        return None
    return int((end - start).total_seconds() // 60)


@dataclass(frozen=True)
class Observation:
    id: str
    key: Key = field(repr=False)
    start: datetime | None
    end: datetime | None
    _: KW_ONLY
    provider: str
    approved: bool = False
    interrupted: bool = False
    exceptional: bool = False
    planned_start: datetime | None = None
    planned_end: datetime | None = None

    def __post_init__(self):
        _reference(self.id)
        _reference(self.provider)
        _validate(self.key, observation=True)
        if any(type(flag) is not bool for flag in (self.approved, self.interrupted, self.exceptional)):
            raise ValueError("Timing flags must be explicit booleans.")
        for name in ("start", "end", "planned_start", "planned_end"):
            object.__setattr__(self, name, _utc(getattr(self, name)))

    @property
    def minutes(self) -> int | None:
        return _minutes(self.start, self.end)

    @property
    def variance(self) -> int | None:
        """Positive values are overruns against the original planned duration."""
        planned = _minutes(self.planned_start, self.planned_end)
        if self.minutes is None or planned is None:
            return None
        return self.minutes - planned


@dataclass(frozen=True)
class Revision:
    version: int
    action: str
    key: Key = field(repr=False)
    observation: Observation | None = None
    override: int | None = None
    actor: str | None = None
    reason: str | None = None


@dataclass(frozen=True)
class Forecast:
    version: int
    key: Key = field(repr=False)
    minutes: int
    source: str
    confidence: str
    samples: int
    excluded: Mapping[str, str]
    default: int
    minimum: int
    min_samples: int


def _overlaps(records: dict[str, Observation]) -> set[str]:
    """Sweep each provider's intervals. Touching endpoints do not overlap."""
    ordered = sorted((s for s in records.values() if s.minutes is not None),
                     key=lambda s: (s.provider, s.start))
    conflicts = set()
    longest = None
    for sample in ordered:
        if longest is None or longest.provider != sample.provider:
            longest = sample
            continue
        if sample.start < longest.end:
            conflicts.update((sample.id, longest.id))
        if sample.end > longest.end:
            longest = sample
    return conflicts


def _exclusion(sample: Observation, conflicts: set[str]) -> str | None:
    if not sample.approved:
        return "Unapproved"
    if sample.interrupted:
        return "Interrupted"
    if sample.exceptional:
        return "Exceptional delay"
    if sample.minutes is None:
        return "Missing or invalid endpoints"
    if sample.id in conflicts:
        return "Overlapping intervals"
    return None


def _group_samples(records: dict[str, Observation]):
    """Check provider overlap once across all cohorts before grouping usable minutes."""
    values, excluded, seen, unique = {}, {}, set(), {}
    # Equivalent entries under different IDs count once. Conflicting
    # descriptions of the same interval still require review.
    for sample in records.values():
        signature = replace(sample, id="shared")
        if signature not in seen:
            seen.add(signature)
            unique[sample.id] = sample
        else:
            excluded.setdefault(sample.key, {})[sample.id] = "Duplicate interval"

    conflicts = _overlaps(unique)
    for sample in unique.values():
        reason = _exclusion(sample, conflicts)
        if reason:
            excluded.setdefault(sample.key, {})[sample.id] = reason
        else:
            values.setdefault(sample.key, []).append(sample.minutes)
    return values, excluded


class TimingHistory:
    """Append observations, corrections and overrides to a single practice's history."""

    def __init__(self, practice: str):
        _reference(practice)
        self.practice = practice
        self._lock = Lock()
        self._events: list[Revision] = []
        self._current: dict[str, Observation] = {}

    @property
    def version(self) -> int:
        with self._lock:
            return len(self._events)

    @property
    def revisions(self) -> tuple[Revision, ...]:
        with self._lock:
            return tuple(self._events)

    def record(self, sample: Observation) -> None:
        with self._lock:
            previous = self._current.get(sample.id)
            if previous == sample:
                return
            if previous is not None:
                raise ValueError("Correct an existing observation explicitly.")
            self._events.append(Revision(len(self._events) + 1, "record", sample.key, sample))
            self._current[sample.id] = sample

    def correct(self, sample: Observation, *, actor: str, reason: str) -> None:
        _reference(actor)
        _reference(reason)
        with self._lock:
            if sample.id not in self._current:
                raise ValueError("Unknown observation for this practice.")
            prior = self._current[sample.id]
            if sample.planned_start is None and sample.planned_end is None:
                sample = replace(sample, planned_start=prior.planned_start, planned_end=prior.planned_end)
            if (sample.planned_start, sample.planned_end) != (prior.planned_start, prior.planned_end):
                raise ValueError("Corrections must retain the original plan.")
            self._events.append(Revision(len(self._events) + 1, "correct", sample.key, sample,
                                         actor=actor, reason=reason))
            self._current[sample.id] = sample

    def override(self, key: Key, minutes: int | None, *, actor: str, reason: str) -> None:
        _validate(key)
        _reference(actor)
        _reference(reason)
        if minutes is not None and (type(minutes) is not int or minutes < 1):
            raise ValueError("Supply positive override minutes or None to clear.")
        with self._lock:
            self._events.append(Revision(len(self._events) + 1, "override", key, override=minutes,
                                         actor=actor, reason=reason))

    def forecast(self, key: Key, default: int, minimum: int = 0, min_samples: int = 3,
                 *, version: int | None = None) -> Forecast:
        """Replay any history revision under the specified practice policy."""
        _validate(key)
        with self._lock:
            version = len(self._events) if version is None else version
            if type(version) is not int or not 0 <= version <= len(self._events):
                raise ValueError("Unknown timing history revision.")
            snapshot = self._events[:version]
        records, override = {}, None
        for event in snapshot:
            if event.observation is not None:
                records[event.observation.id] = event.observation
            elif event.key == key:
                override = event.override

        groups, exclusions = _group_samples(records)
        values, excluded = groups.get(key, []), MappingProxyType(exclusions.get(key, {}))
        minutes = learned_minutes(values, default, minimum, min_samples)
        if key[0] == "contact" and default == 0:
            raise ValueError("A contact forecast needs a positive practice default.")
        sufficient = len(values) >= min_samples
        source = "learned" if sufficient else "default"
        if override is not None:
            source, minutes = "override", max(override, minimum)
        return Forecast(version, key, minutes, source, "sufficient" if sufficient else "sparse",
                        len(values), excluded, default, minimum, min_samples)
