"""Own-record eligibility from trusted, contemporaneous roster facts."""

from dataclasses import dataclass


@dataclass(frozen=True)
class AuthorityMember:
    roster_id: str
    party_id: str | None
    kind: str
    roles: tuple[str, ...]
    act_role: str | None = None
    accountant: bool = False
    sponsor: str | None = None


@dataclass(frozen=True)
class OwnReviewRoute:
    mode: str
    owner: str
    accountant: str | None
    roster_evidence: list[dict[str, object]]


def route_own_review(proposer, roster, *, excluded_parties=()):
    """Apply the grant-based one-person rule to a same-party protected act."""
    others = sorted((member for member in roster if member.roster_id != proposer.roster_id),
                    key=lambda member: member.roster_id)
    evidence = [{"roster_id": member.roster_id, "roles": list(member.roles)} for member in others]
    independent = [
        member for member in others
        if member.kind == "human" and member.party_id and member.party_id != proposer.party_id
        and member.party_id not in excluded_parties
    ]
    reviewer = next((member for member in independent if member.act_role), None)
    if reviewer:
        return OwnReviewRoute("independent", reviewer.roster_id, None, evidence)

    # An eligible agent with an independent or unverified sponsor prevents the
    # one-person exception. This named-human command does not sign for agents.
    by_roster = {member.roster_id: member for member in roster}
    for member in others:
        if member.kind == "agent" and member.act_role:
            sponsor = by_roster.get(member.sponsor)
            if not sponsor or sponsor.kind != "human" or sponsor.party_id != proposer.party_id:
                return OwnReviewRoute("awaiting_independent_reviewer", proposer.roster_id, None, evidence)

    accountant = next((member for member in independent if member.accountant), None)
    if accountant:
        return OwnReviewRoute("one_person", proposer.roster_id, accountant.roster_id, evidence)
    return OwnReviewRoute("awaiting_accountant", proposer.roster_id, None, evidence)
