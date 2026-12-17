"""Decide which held charges to re-scrub when participation is approved.

Input comes from the trusted enrollment and charge records, never the EDI
settings or the scheduler. The caller supplies the complete outstanding queue
under lock and submits the eligible subset in the same transaction. This
module neither grants participation nor submits a claim.
"""

from dataclasses import dataclass, fields
from datetime import date
from enum import Enum
from typing import Callable, Iterable


def _identifier(value: str) -> bool:
    return isinstance(value, str) and bool(value) and value == value.strip()


@dataclass(frozen=True, repr=False)
class ParticipationKey:
    practice: str
    office: str
    location: str
    booked_clinician: str
    billing_npi: str
    tax_qualifier: str
    tax_id: str
    payer: str
    filing: str
    product: str
    rendering_npi: str

    def __post_init__(self):
        if not all(_identifier(getattr(self, f.name)) for f in fields(self)):
            raise ValueError("Incomplete participation scope.")


@dataclass(frozen=True)
class Approval:
    key: ParticipationKey
    evidence_ref: str
    effective: date
    through: date | None = None

    def __post_init__(self):
        if not isinstance(self.key, ParticipationKey) or not _identifier(self.evidence_ref):
            raise ValueError("An approval requires a scope and an evidence reference.")
        if type(self.effective) is not date or (
            self.through is not None and (type(self.through) is not date or self.through < self.effective)
        ):
            raise ValueError("Invalid participation dates.")


@dataclass(frozen=True, repr=False)
class HeldCharge:
    case_id: str
    key: ParticipationKey
    appointment: str
    service_day: date
    place_of_service: str
    cents: int

    def __post_init__(self):
        if not isinstance(self.key, ParticipationKey) or not all(
            _identifier(x) for x in (self.case_id, self.appointment, self.place_of_service)
        ):
            raise ValueError("Incomplete held charge.")
        if type(self.service_day) is not date or type(self.cents) is not int or self.cents <= 0:
            raise ValueError("Invalid service day or charge amount.")


class Outcome(Enum):
    ELIGIBLE = "eligible"
    BEFORE_EFFECTIVE = "before_effective"
    AFTER_TERM = "after_term"
    OTHER_PARTICIPATION = "other_participation"
    RECHECK_FAILED = "recheck_failed"


@dataclass(frozen=True)
class ReleasePlan:
    approval: Approval
    decisions: tuple[tuple[HeldCharge, Outcome], ...]

    def cases(self, outcome: Outcome) -> tuple[str, ...]:
        return tuple(item.case_id for item, decision in self.decisions if decision is outcome)

    def cents(self, outcome: Outcome) -> int:
        return sum(item.cents for item, decision in self.decisions if decision is outcome)

    @property
    def needs_disposition(self) -> bool:
        return any(decision in (Outcome.BEFORE_EFFECTIVE, Outcome.AFTER_TERM)
                   for _, decision in self.decisions)


def plan_release(
    approval: Approval,
    outstanding: Iterable[HeldCharge],
    rescrub: Callable[[HeldCharge], bool],
) -> ReleasePlan:
    """Review the queue for one approval. An unavailable scrub aborts the plan.

    The scrub must compare the original charge to current coverage, service
    facts and the approved renderer. Only an explicit True passes. An
    expected refusal leaves one case for review. Operational errors propagate.
    """
    if not isinstance(approval, Approval):
        raise ValueError("A participation approval is required.")
    queue = tuple(outstanding)
    if not all(isinstance(row, HeldCharge) for row in queue):
        raise ValueError("Invalid held charge.")
    if len({row.case_id for row in queue}) != len(queue):
        raise ValueError("Duplicate held charge.")
    decisions = []
    for row in sorted(queue, key=lambda item: item.case_id):
        if row.key != approval.key:
            outcome = Outcome.OTHER_PARTICIPATION
        elif row.service_day < approval.effective:
            outcome = Outcome.BEFORE_EFFECTIVE
        elif approval.through is not None and row.service_day > approval.through:
            outcome = Outcome.AFTER_TERM
        elif rescrub(row) is True:
            outcome = Outcome.ELIGIBLE
        else:
            outcome = Outcome.RECHECK_FAILED
        decisions.append((row, outcome))
    return ReleasePlan(approval, tuple(decisions))
