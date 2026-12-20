"""Synthetic household intake. Shared answers are proposals, never authority.

The session submits the resulting forms with register_family. Only the trusted
practice adapter may review them after matching and checking each relationship.
"""

from dataclasses import dataclass
from typing import Iterable, Mapping

from .accounts import Member, PortalAccounts, _references


@dataclass(frozen=True, slots=True, repr=False)
class Answers:
    """Opaque references confirmed together. Omitted fields can inherit a default."""

    contact: str | None = None
    guarantor: str | None = None
    confirmed: bool = False

    def __post_init__(self):
        supplied = tuple(ref for ref in (self.contact, self.guarantor) if ref is not None)
        _references(*supplied)
        if not isinstance(self.confirmed, bool) or (supplied and not self.confirmed):
            raise ValueError("Confirm the proposed answers before using them.")


@dataclass(frozen=True, slots=True, repr=False)
class FamilyForm(Member):
    """Retain the original choices so even a changed, masked default fails a retry."""

    defaults: Answers
    override: Answers

    def __post_init__(self):
        Member.__post_init__(self)
        if not isinstance(self.defaults, Answers) or not isinstance(self.override, Answers):
            raise ValueError("Use confirmed household answers.")

    @property
    def answers(self) -> Answers:
        contact = self.override.contact or self.defaults.contact
        guarantor = self.override.guarantor or self.defaults.guarantor
        return Answers(contact, guarantor, confirmed=bool(contact or guarantor))


def family_forms(members: Iterable[Member], *, defaults: Answers | None = None,
                 overrides: Mapping[str, Answers] | None = None) -> tuple[FamilyForm, ...]:
    """Build ordered forms for PortalSession.register_family, keyed by intake reference."""
    people = tuple(members)
    if any(not isinstance(person, Member) or isinstance(person, FamilyForm) for person in people):
        raise ValueError("Start from the original member list so individual choices are preserved.")
    shared = Answers() if defaults is None else defaults
    individual = {} if overrides is None else dict(overrides)
    if individual.keys() - {person.ref for person in people}:
        raise ValueError("Only selected members can have individual answers.")
    return tuple(FamilyForm(person.ref, person.relationship, shared,
                            individual.get(person.ref, Answers())) for person in people)


def review_family(store: PortalAccounts, pending: Mapping[str, str], *,
                  evidence: Mapping[str, str], operations: Iterable[str]) -> dict[str, str]:
    """Approve verified members and return only the pending subject and receipt pairs.

    Both the subject mapping and per-receipt evidence are trusted practice inputs.
    Unresolved matches and unverified relationships are held identically. Retrying
    a completed decision relies on the original approval's replay checks.
    """
    outstanding = dict(pending)
    proofs = dict(evidence)
    receipts = set(outstanding.values())
    _references(*outstanding, *receipts, *proofs.values())
    if len(receipts) != len(outstanding) or proofs.keys() - receipts:
        raise ValueError("Check the receipts in this review.")
    if receipts.intersection(proofs.values()) or len(set(proofs.values())) != len(proofs):
        raise ValueError("Supply independent evidence for each approval.")
    rights = frozenset(operations)
    if not rights or not rights.issubset({"view", "schedule", "documents", "intake", "check_in"}):
        raise ValueError("Choose explicit nonfinancial patient operations.")

    held = {}
    for subject, receipt in outstanding.items():
        if receipt not in proofs:
            held[subject] = receipt
            continue
        try:
            store.approve_patient(receipt, subject, evidence=proofs[receipt], operations=rights)
        except ValueError:
            # A stale or conflicting approval needs separate practice review.
            # Keep it indistinguishable from other holds and continue with siblings.
            held[subject] = receipt
    return held
