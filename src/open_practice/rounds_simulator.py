"""Practice-only, offline comparisons for confirmed blocks of rounds.

The caller supplies authorized synthetic references, a directed travel snapshot
for the selected departure period and requests in priority order. Screen staff,
resources, committed visits and time windows before calling. This planner has
no calendar, persistence, routing service, payroll or billing connection.
"""

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from decimal import Decimal, ROUND_HALF_UP
from fractions import Fraction
from itertools import combinations, pairwise, permutations
from math import ceil


def _count(value: int, minimum: int = 0) -> int:
    if type(value) is not int or value < minimum:
        raise ValueError(f"Expected a whole number of at least {minimum}.")
    return value


def _reference(value: str) -> None:
    if not isinstance(value, str) or not value.strip():
        raise ValueError("Provide a nonempty reference.")


def _sites(values: Iterable[str]) -> tuple[str, ...]:
    if isinstance(values, str):
        raise ValueError("Provide a collection of site references.")
    sites = tuple(values)
    for site in sites:
        _reference(site)
    if len(set(sites)) != len(sites):
        raise ValueError("A route can include each site only once.")
    return sites


@dataclass(frozen=True)
class Block:
    """Minutes available after other commitments. Endpoints stay private."""

    provider: str
    minutes: int
    start: str = field(repr=False)
    end: str = field(repr=False)
    eligible_sites: frozenset[str]
    buffer: int = 0
    transition: int = 0

    def __post_init__(self):
        for ref in (self.provider, self.start, self.end):
            _reference(ref)
        object.__setattr__(self, "eligible_sites", frozenset(_sites(self.eligible_sites)))
        if _count(self.buffer) > _count(self.minutes, 1):
            raise ValueError("The buffer exceeds the block.")
        _count(self.transition)


@dataclass(frozen=True)
class Visit:
    """A distinct need, with None indicating a duration awaiting review."""

    id: str
    site: str
    minutes: int | None

    def __post_init__(self):
        _reference(self.id)
        _reference(self.site)
        if self.minutes is not None:
            _count(self.minutes, 1)


@dataclass(frozen=True)
class Stop:
    site: str
    scheduled: tuple[str, ...]
    patient_minutes: int
    overhead_minutes: int


@dataclass(frozen=True)
class Plan:
    stops: tuple[Stop, ...]
    drive_minutes: int
    buffer_minutes: int
    remaining_minutes: int
    pending: tuple[str, ...]

    @property
    def order(self) -> tuple[str, ...]:
        return tuple(stop.site for stop in self.stops)

    @property
    def scheduled(self) -> tuple[str, ...]:
        return tuple(visit for stop in self.stops for visit in stop.scheduled)

    @property
    def patient_minutes(self) -> int:
        return sum(stop.patient_minutes for stop in self.stops)

    @property
    def overhead_minutes(self) -> int:
        """Includes setup at each site and transitions between residents."""
        return sum(stop.overhead_minutes for stop in self.stops)


@dataclass(frozen=True)
class Simulation:
    best: Plan | None
    baseline: Plan | None
    alternatives: tuple[Plan, ...]
    reasons: dict[str, str]
    missing_travel: bool


Travel = Mapping[tuple[str, str], int]
Overhead = Mapping[str, int]


def _driving(block: Block, order: tuple[str, ...], travel: Travel) -> int | None:
    minutes = 0
    for start, end in pairwise((block.start, *order, block.end)):
        if start == end:
            continue
        if (start, end) not in travel:
            return None
        minutes += _count(travel[start, end])
    return minutes


def _fit(block: Block, visits: tuple[Visit, ...], order: tuple[str, ...],
         driving: int, overhead: Overhead) -> Plan | None:
    free = block.minutes - block.buffer - driving - sum(overhead[site] for site in order)
    if free < 0:
        return None

    # Select in priority order first, then show the selected visits in route order.
    selected = {site: [] for site in order}
    patient = dict.fromkeys(order, 0)
    pending = []
    for visit in visits:
        if visit.site not in selected or visit.minutes is None:
            pending.append(visit.id)
            continue
        transition = block.transition if selected[visit.site] else 0
        if free < transition + visit.minutes:
            pending.append(visit.id)
            continue
        selected[visit.site].append(visit.id)
        patient[visit.site] += visit.minutes
        free -= transition + visit.minutes
    stops = tuple(
        Stop(site, tuple(selected[site]), patient[site],
             overhead[site] + max(0, len(selected[site]) - 1) * block.transition)
        for site in order
    )
    return Plan(stops, driving, block.buffer, free, tuple(pending))


def _validate_requests(requests: tuple[Visit, ...]) -> None:
    if len({v.id for v in requests}) != len(requests):
        raise ValueError("Each visit needs a unique reference.")


def _candidate_orders(block: Block, requests: tuple[Visit, ...], mandatory: frozenset[str],
                      original: tuple[str, ...], overhead: Overhead) -> Iterable[tuple[str, ...]]:
    sites = mandatory | ({v.site for v in requests if v.minutes is not None} & block.eligible_sites)
    if not mandatory <= block.eligible_sites:
        raise ValueError("The provider is ineligible for a required site.")
    if len(sites) > 3 or len(original) > 3:
        raise ValueError("Select at most three eligible sites per simulation.")
    for site in sites:
        if site not in overhead:
            raise ValueError("Supply a reviewed overhead estimate for every candidate site.")
        _count(overhead[site])

    candidates = sorted(sites)
    for size in range(max(1, len(mandatory)), len(sites) + 1):
        for order in permutations(candidates, size):
            if mandatory.issubset(order):
                yield order


def _baseline(block: Block, requests: tuple[Visit, ...], mandatory: frozenset[str],
              original: tuple[str, ...], travel: Travel, overhead: Overhead) -> tuple[Plan | None, bool]:
    # The baseline can include stops whose residents still need a time
    # estimate. Charge for those stops without proposing them as optional work.
    if not original or not mandatory.issubset(original):
        return None, False
    if not block.eligible_sites.issuperset(original) or not all(site in overhead for site in original):
        return None, False
    for site in original:
        _count(overhead[site])
    driving = _driving(block, original, travel)
    if driving is None:
        return None, True
    return _fit(block, requests, original, driving, overhead), False


def _pending_reasons(requests: tuple[Visit, ...], best: Plan | None, eligible: frozenset[str],
                     reachable: set[str]) -> dict[str, str]:
    assigned = set(best.scheduled) if best else set()
    reasons = {}
    for visit in requests:
        if visit.id in assigned:
            continue
        if visit.site not in eligible:
            reason = "Provider ineligible for site"
        elif visit.minutes is None:
            reason = "Duration needs review"
        elif visit.site not in reachable:
            reason = "Missing travel estimate"
        else:
            reason = "Insufficient capacity on selected route"
        reasons[visit.id] = reason
    return reasons


def simulate(block: Block, visits: Iterable[Visit], travel: Travel, overhead: Overhead,
             *, required: Iterable[str] = (), baseline: Iterable[str] | None = None) -> Simulation:
    """Compare all orders of up to three candidate sites in a single block.

    Select the earliest requested visits that fit, breaking ties on driving,
    overhead and site reference. Optional stops require a scheduled resident.
    Required stops reserve travel and setup even with no residents. Missing
    legs are never reversed or treated as free. An infeasible baseline or
    proposal is returned as None. No private endpoints appear in the result.
    """
    requests = tuple(visits)
    _validate_requests(requests)
    mandatory = frozenset(_sites(required))
    original = _sites(baseline) if baseline is not None else ()
    orders = tuple(_candidate_orders(block, requests, mandatory, original, overhead))
    current, missing_travel = _baseline(block, requests, mandatory, original, travel, overhead)

    plans = []
    reachable = set()
    for order in orders:
        driving = _driving(block, order, travel)
        if driving is None:
            missing_travel = True
            continue
        reachable.update(order)
        plan = _fit(block, requests, order, driving, overhead)
        if plan is None:
            continue
        if all(stop.scheduled or stop.site in mandatory for stop in plan.stops):
            plans.append(plan)

    def rank(plan: Plan):
        pending = set(plan.pending)
        return tuple(v.id in pending for v in requests), plan.drive_minutes, plan.overhead_minutes, plan.order

    plans.sort(key=rank)
    best = plans[0] if plans else None
    reasons = _pending_reasons(requests, best, block.eligible_sites, reachable)
    return Simulation(best, current, tuple(plans[1:]), reasons, missing_travel)


@dataclass(frozen=True)
class Rebalance:
    baseline: tuple[Plan, Plan]
    proposal: tuple[Plan, Plan]
    moved_sites: tuple[str, ...]

    @property
    def saved_minutes(self) -> int:
        return sum(p.drive_minutes for p in self.baseline) - sum(p.drive_minutes for p in self.proposal)


def _partitions(first: Block, second: Block, sites: tuple[str, ...], original_left: tuple[str, ...],
                fixed: frozenset[str]):
    """Distribute all stops once across eligible blocks of up to three sites."""
    for count in range(max(1, len(sites) - 3), min(3, len(sites) - 1) + 1):
        for left in combinations(sites, count):
            right = tuple(site for site in sites if site not in left)
            moved = tuple(site for site in sites if (site in left) != (site in original_left))
            if fixed.intersection(moved):
                continue
            if not first.eligible_sites.issuperset(left) or not second.eligible_sites.issuperset(right):
                continue
            yield left, right, moved


def _validate_windows(a: tuple[str, ...], b: tuple[str, ...], protected: Iterable[str],
                      requests: tuple[Visit, ...]) -> tuple[tuple[str, ...], frozenset[str]]:
    sites = _sites(a + b)
    if not 1 <= len(a) <= 3 or not 1 <= len(b) <= 3:
        raise ValueError("Each window needs one to three distinct stops.")
    fixed = frozenset(_sites(protected))
    if not fixed.issubset(sites) or any(v.site not in sites for v in requests):
        raise ValueError("Each visit and protected site must belong to the baseline.")
    _validate_requests(requests)
    return sites, fixed


def rebalance_pair(first: Block, second: Block, visits: Iterable[Visit], travel: Travel,
                   overhead: Overhead, baseline: tuple[tuple[str, ...], tuple[str, ...]],
                   *, protected: Iterable[str] = ()) -> Rebalance:
    """Compare two distinct flexible windows with at most three stops each.

    Move whole sites only. A site appears once in this pair. Protect its
    window with 'protected', and exclude time-locked work from both inputs.
    Supply only visits cleared for either window and a comparable travel
    snapshot. Retain every stop and each previously fitting visit.
    """
    a, b = (_sites(order) for order in baseline)
    requests = tuple(visits)
    sites, fixed = _validate_windows(a, b, protected, requests)

    def options(block, order, keep=frozenset()):
        subset = [v for v in requests if v.site in order]
        if keep:
            # Reserve baseline work before filling gaps. A stable sort retains
            # the practice's order within both groups and leaves requests intact.
            subset.sort(key=lambda v: v.id not in keep)
        return simulate(block, subset, travel, overhead, required=order, baseline=order)

    start = options(first, a).baseline, options(second, b).baseline
    if None in start:
        raise ValueError("Each baseline route needs verified travel and enough time for its stops.")

    def rank(pair):
        pending = {ref for plan in pair for ref in plan.pending}
        return tuple(v.id in pending for v in requests), sum(p.drive_minutes for p in pair)

    must_keep = set(start[0].scheduled + start[1].scheduled)
    proposal = Rebalance(start, start, ())
    score = rank(start), 0
    for left, right, moved in _partitions(first, second, sites, a, fixed):
        one = options(first, left, must_keep).best
        two = options(second, right, must_keep).best
        if one is None or two is None or not must_keep.issubset(one.scheduled + two.scheduled):
            continue
        candidate = rank((one, two)), len(moved)
        if candidate < score:
            score = candidate
            proposal = Rebalance(start, (one, two), moved)
    return proposal


def learned_minutes(samples: Iterable[int], default: int, minimum: int = 0,
                    min_samples: int = 3) -> int:
    """Ceiling mean of reviewed, comparable actuals, one kind per call.

    Group visit contact, a directional leg or fixed setup separately. Exclude
    charting and exceptional delays before use. Never lower a policy floor.
    """
    observations = tuple(_count(value) for value in samples)
    estimate = _count(default)
    if len(observations) >= _count(min_samples, 1):
        estimate = -(-sum(observations) // len(observations))
    return max(_count(minimum), estimate)


def territory_gap(demand_minutes: int, capacity_minutes: int) -> int:
    """Shortage within one area, skill and window after subtracting travel."""
    return max(0, _count(demand_minutes) - _count(capacity_minutes))


Money = Decimal | int
_CENT = Decimal("0.01")


def _amount(value: Money) -> Decimal:
    if isinstance(value, bool) or not isinstance(value, (int, Decimal)):
        raise ValueError("Supply an integer or exact decimal amount.")
    amount = Decimal(value)
    if not amount.is_finite() or amount < 0:
        raise ValueError("Supply a finite nonnegative amount.")
    return amount


def _decimal(amount: Fraction) -> Decimal:
    return Decimal(amount.numerator) / amount.denominator


@dataclass(frozen=True)
class Economics:
    revenue: Decimal
    contribution: Decimal
    exact_cost: Fraction
    profit: Decimal
    margin_percent: Decimal | None

    @property
    def cost(self) -> Decimal:
        """Display cost. Pass the full Economics object to coverage_quote."""
        return _decimal(self.exact_cost)


def profitability(visits: int, net_per_visit: Money, provider_minutes: int, hourly_cost: Money,
                  direct_cost: Money, overhead: Money) -> Economics:
    """Estimate period results. Include all paid travel and setup minutes once."""
    revenue = _count(visits) * _amount(net_per_visit)
    labor = _count(provider_minutes) * Fraction(_amount(hourly_cost)) / 60
    direct = labor + Fraction(_amount(direct_cost))
    cost = direct + Fraction(_amount(overhead))
    profit = _decimal(Fraction(revenue) - cost)
    margin = (100 * profit / revenue).quantize(_CENT, rounding=ROUND_HALF_UP) if revenue else None
    return Economics(revenue, _decimal(Fraction(revenue) - direct), cost, profit, margin)


@dataclass(frozen=True)
class CoverageQuote:
    per_round: Decimal
    monthly: Decimal
    round_fees: Decimal
    retainer_fees: Decimal


def coverage_quote(cost: Money | Economics, margin_percent: Money, rounds: int,
                   months: int = 12) -> CoverageQuote:
    """Price a constant reserved cost per round with no clinical receipts.

    Supply the full profitability result to retain fractional labor costs,
    or an exact scalar amount. Each option rounds only its final fee to cents.
    Use the actual count of covered dates and full monthly periods.
    """
    _count(rounds, 1)
    _count(months, 1)
    target = Fraction(_amount(margin_percent))
    denominator = 100 - target
    if denominator <= 0:
        raise ValueError("The target margin must be below 100 percent.")
    basis = cost.exact_cost if isinstance(cost, Economics) else Fraction(_amount(cost))
    if basis < 0:
        raise ValueError("Cost cannot be negative.")
    required_cents = basis * 10_000 / denominator
    per_round = Decimal(ceil(required_cents)).scaleb(-2)
    monthly = Decimal(ceil(required_cents * rounds / months)).scaleb(-2)
    return CoverageQuote(per_round, monthly, per_round * rounds, monthly * months)
