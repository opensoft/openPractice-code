"""Review two flexible rounds blocks in one synthetic practice.

A weekly trigger is an explicit call. There is no job, publication, calendar
mutation or persistent store. The trusted reader supplies a coherent snapshot
for the requested Monday, including all current constraints and availability.
"""

from collections.abc import Callable
from dataclasses import KW_ONLY, dataclass, field, replace
from datetime import date, timedelta
from threading import Lock
from types import MappingProxyType
from uuid import uuid4

from .rounds_simulator import Block, Overhead, Rebalance, Travel, Visit, rebalance_pair


def _reference(ref: str) -> None:
    if not isinstance(ref, str) or not ref or ref != ref.strip():
        raise ValueError("Expected a nonempty reference without surrounding whitespace.")


def _sites(values) -> tuple[str, ...]:
    if isinstance(values, str):
        raise ValueError("Supply a collection of site references.")
    return tuple(values)


@dataclass(frozen=True)
class WeekInputs:
    """Advance the calendar and timing revisions independently.

    The calendar owner covers bookings, callouts, cohorts and policy changes.
    The timing owner advances timing_revision for newly recorded observations.

    Protected sites stay in their assigned block. Account for time-locked
    appointments separately before supplying flexible capacity and visits.
    """

    first: Block
    second: Block
    visits: tuple[Visit, ...]
    travel: Travel = field(repr=False)
    overhead: Overhead
    baseline: tuple[tuple[str, ...], tuple[str, ...]]
    _: KW_ONLY
    revision: int
    protected: tuple[str, ...] = ()
    timing_revision: int = 0

    def __post_init__(self):
        if type(self.revision) is not int or self.revision < 1:
            raise ValueError("Expected a positive revision.")
        if type(self.timing_revision) is not int or self.timing_revision < 0:
            raise ValueError("Expected a nonnegative timing revision.")
        object.__setattr__(self, "visits", tuple(self.visits))
        object.__setattr__(self, "baseline", tuple(_sites(order) for order in self.baseline))
        object.__setattr__(self, "protected", _sites(self.protected))
        object.__setattr__(self, "travel", MappingProxyType(dict(self.travel)))
        object.__setattr__(self, "overhead", MappingProxyType(dict(self.overhead)))

    def advanced_from(self, prior: "WeekInputs") -> bool:
        """Reject a rollback of either source before recording any review decision."""
        if self.revision < prior.revision or self.timing_revision < prior.timing_revision:
            raise ValueError("The practice returned an older revision.")
        return self.revision > prior.revision or self.timing_revision > prior.timing_revision

    def compare(self) -> Rebalance:
        return rebalance_pair(self.first, self.second, self.visits, self.travel,
                              self.overhead, self.baseline, protected=self.protected)


@dataclass(frozen=True)
class Proposal:
    id: str
    week: date
    revision: int
    trigger: str
    actor: str
    result: Rebalance
    status: str = "pending"
    reviewer: str | None = None
    timing_revision: int = 0

    def closed(self, status: str, reviewer: str | None = None) -> "Proposal":
        """Retain the original comparison and record its final disposition."""
        return replace(self, status=status, reviewer=reviewer)


@dataclass(frozen=True)
class ReviewEvent:
    practice: str
    proposal_id: str
    week: date
    revision: int
    actor: str
    action: str
    status: str
    observed_revision: int | None
    timing_revision: int = 0
    observed_timing_revision: int | None = None


class RebalanceReview:
    """One instance per practice. Callbacks run under the local review lock.

    Approving records a staff preference only. Repeated triggers for the
    same week and snapshot return the original proposal, including its decision.
    """

    def __init__(self, practice: str, *, authorize: Callable[[str, str], bool],
                 read: Callable[[str, date], WeekInputs]):
        _reference(practice)
        self._practice = practice
        self._authorize = authorize
        self._read = read
        self._lock = Lock()
        # A newer snapshot can be observed during review before it has a proposal.
        self._latest: dict[date, tuple[WeekInputs, str | None]] = {}
        self._proposals: dict[str, Proposal] = {}
        self._events: list[ReviewEvent] = []
        self._decision_store = None

    def bind_decisions(self, store):
        """Attach the host decision journal before the first proposal."""
        with self._lock:
            if self._proposals or self._decision_store is not None:
                raise ValueError("Attach one decision journal to a fresh board.")
            self._decision_store = store

    @property
    def practice(self):
        return self._practice

    def _check(self, actor: str) -> None:
        _reference(actor)
        if self._authorize(actor, self._practice) is not True:
            raise PermissionError("Current practice staff access is required.")

    def _record(self, proposal: Proposal, actor: str, action: str, observed: WeekInputs | None) -> Proposal:
        if self._decision_store is not None:
            proposal = self._decision_store.reconcile(proposal)
        self._proposals[proposal.id] = proposal
        self._events.append(ReviewEvent(self._practice, proposal.id, proposal.week,
                                        proposal.revision, actor, action, proposal.status,
                                        observed.revision if observed else None, proposal.timing_revision,
                                        observed.timing_revision if observed else None))
        return proposal

    def _previous(self, actor: str, week: date, current: WeekInputs) -> Proposal | None:
        if week in self._latest:
            previous, ref = self._latest[week]
            advanced = current.advanced_from(previous)
            if current == previous:
                return self._proposals.get(ref) if ref else None
            if ref and self._proposals[ref].status == "pending":
                stale = self._proposals[ref].closed("stale")
                self._record(stale, actor, "supersede", current)
            if not advanced:
                raise ValueError("Changed inputs require a newer revision.")
        self._latest[week] = current, None
        return None

    def propose(self, actor: str, day: date, *, trigger: str = "manual") -> Proposal:
        with self._lock:
            self._check(actor)
            if type(day) is not date or trigger not in ("manual", "weekly"):
                raise ValueError("Provide a local date and a manual or weekly trigger.")
            week = day - timedelta(days=day.weekday())
            current = self._read(self._practice, week)
            self._check(actor)
            previous = self._previous(actor, week, current)
            if previous is not None:
                if self._decision_store is not None and previous.status == "pending":
                    previous = self._decision_store.reconcile(previous)
                    self._proposals[previous.id] = previous
                return previous
            proposal = Proposal(uuid4().hex, week, current.revision, trigger, actor, current.compare(),
                                timing_revision=current.timing_revision)
            recorded = self._record(proposal, actor, trigger, current)
            self._latest[week] = current, recorded.id
            return recorded

    def comparison(self, actor, monday, revision, timing_revision):
        """Check a queued comparison without generating a manual proposal on read."""
        with self._lock:
            self._check(actor)
            if type(monday) is not date or monday.weekday() != 0:
                raise ValueError("Select the Monday of the review week.")
            current = self._read(self._practice, monday)
            self._check(actor)
            if (current.revision, current.timing_revision) != (revision, timing_revision):
                return None
            prior = self._latest.get(monday)
            if prior:
                snapshot, ref = prior
                if snapshot != current or not ref or self._proposals[ref].status != "pending":
                    return None
            return current.compare()

    def review(self, actor: str, proposal_id: str, decision: str) -> Proposal:
        with self._lock:
            self._check(actor)
            proposal = self._proposals.get(proposal_id)
            if proposal is None or proposal.status != "pending":
                raise ValueError("Select a pending proposal for this practice.")
            if decision == "decline":
                declined = proposal.closed("declined", actor)
                return self._record(declined, actor, decision, None)
            if decision != "approve":
                raise ValueError("Choose approve or decline.")
            snapshot, _ = self._latest[proposal.week]
            current = self._read(self._practice, proposal.week)
            self._check(actor)
            if current.advanced_from(snapshot):
                self._latest[proposal.week] = current, None
            status = "approved" if current == snapshot else "stale"
            reviewed = proposal.closed(status, actor)
            return self._record(reviewed, actor, decision, current)

    def history(self, actor: str) -> tuple[Proposal, ...]:
        with self._lock:
            self._check(actor)
            return tuple(self._proposals.values())

    def audit(self, actor: str) -> tuple[ReviewEvent, ...]:
        with self._lock:
            self._check(actor)
            return tuple(self._events)
