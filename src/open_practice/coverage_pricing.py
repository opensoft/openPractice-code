"""Internal zero-visit coverage preview for one complete calendar year.

The caller checks practice management access. A facility-specific override
additionally needs a current authorization callback for the actor and site.
This simulation has no agreement, invoicing or patient records connection.
"""

from collections import Counter
from collections.abc import Callable, Iterable
from dataclasses import KW_ONLY, dataclass, field
from datetime import date, timedelta
from decimal import Decimal
from fractions import Fraction

from .rounds_simulator import CoverageQuote, Economics, Money, coverage_quote, profitability


def _reference(value: str) -> None:
    if not isinstance(value, str) or not value or value != value.strip():
        raise ValueError("Supply a nonempty reference without surrounding whitespace.")


def _dates(values: Iterable[date], year: int) -> tuple[date, ...]:
    if not isinstance(values, Iterable) or isinstance(values, (str, bytes)):
        raise ValueError("Specify the calendar exceptions.")
    days = tuple(values)
    if any(type(day) is not date or day.year != year for day in days):
        raise ValueError("Supply local dates within the coverage year.")
    return tuple(sorted(set(days)))


@dataclass(frozen=True)
class Calendar:
    """One weekly round, plus explicit additions and closures, over 12 full months.

    Weekdays use Monday=0. Excluded and holiday dates remove coverage.
    A month with no rounds still counts as one full retainer period.
    """

    year: int
    weekday: int = 1
    _: KW_ONLY
    excluded: tuple[date, ...] = ()
    holidays: tuple[date, ...] = ()
    included: tuple[date, ...] = ()

    def __post_init__(self):
        if type(self.year) is not int or not 1 <= self.year <= 9999:
            raise ValueError("Supply a complete calendar year.")
        if type(self.weekday) is not int or not 0 <= self.weekday <= 6:
            raise ValueError("Supply a weekday from Monday (0) to Sunday (6).")
        for name in ("excluded", "holidays", "included"):
            object.__setattr__(self, name, _dates(getattr(self, name), self.year))
        if set(self.included).intersection(self.holidays + self.excluded):
            raise ValueError("A covered date cannot also be a closure.")

    @property
    def dates(self) -> tuple[date, ...]:
        start = date(self.year, 1, 1)
        length = (date(self.year, 12, 31) - start).days + 1
        offsets = range((self.weekday - start.weekday()) % 7, length, 7)
        weekly = {start + timedelta(days=offset) for offset in offsets}
        return tuple(sorted(weekly.union(self.included).difference(self.holidays, self.excluded)))


@dataclass(frozen=True)
class Reservation:
    """Minutes and costs per round. Vehicle and allocated overhead exclude labor."""

    on_site: int
    driving: int
    setup: int
    hourly_cost: Money
    vehicle: Money
    overhead: Money

    def zero_visits(self) -> Economics:
        minutes = (self.on_site, self.driving, self.setup)
        if any(type(m) is not int or m < 0 for m in minutes):
            raise ValueError("Supply each time component as nonnegative whole minutes.")
        return profitability(0, 0, sum(minutes), self.hourly_cost, self.vehicle, self.overhead)


@dataclass(frozen=True)
class MarginOverride:
    margin: Money
    actor: str
    reason: str

    def __post_init__(self):
        _reference(self.actor)
        _reference(self.reason)


@dataclass(frozen=True)
class MonthlyProjection:
    month: int
    rounds: int
    cost: Decimal
    round_fees: Decimal
    retainer_fees: Decimal


def _display(value: Fraction) -> Decimal:
    return Decimal(value.numerator) / value.denominator


@dataclass(frozen=True)
class Projection:
    facility: str
    version: int
    source: str
    reservation: Reservation
    calendar: Calendar
    default_margin: Money
    override: MarginOverride | None
    dates: tuple[date, ...]
    economics: Economics
    quote: CoverageQuote
    months: tuple[MonthlyProjection, ...]
    rounding: str = field(default="Round each final fee up to cents independently", init=False)

    @property
    def margin(self) -> Money:
        return self.override.margin if self.override else self.default_margin

    @property
    def rounds(self) -> int:
        return len(self.dates)

    @property
    def cost(self) -> Decimal:
        return self.economics.cost

    @property
    def annual_cost(self) -> Decimal:
        return _display(self.economics.exact_cost * self.rounds)

    @property
    def round_profit(self) -> Decimal:
        return _display(Fraction(self.quote.round_fees) - self.economics.exact_cost * self.rounds)

    @property
    def retainer_profit(self) -> Decimal:
        return _display(Fraction(self.quote.retainer_fees) - self.economics.exact_cost * self.rounds)

    @property
    def rounding_difference(self) -> Decimal:
        """Annual per-round revenue less flat revenue after each independent ceiling."""
        return self.quote.round_fees - self.quote.retainer_fees


def simulate_coverage(reservation: Reservation, calendar: Calendar, default_margin: Money, *,
                      facility: str, version: int, source: str,
                      override: MarginOverride | None = None,
                      authorize: Callable[[str, str], bool] | None = None) -> Projection:
    """Compare mutually exclusive prices without activation or clinical receipts."""
    _reference(facility)
    _reference(source)
    if type(version) is not int or version < 1:
        raise ValueError("Supply a positive assumptions version.")
    if not isinstance(reservation, Reservation) or not isinstance(calendar, Calendar):
        raise ValueError("Supply complete reservation assumptions and a coverage year.")
    dates = calendar.dates
    if not dates:
        raise ValueError("At least one covered date is required.")
    economics = reservation.zero_visits()
    quote = coverage_quote(economics, default_margin, len(dates))
    if override is not None:
        if authorize is None or authorize(override.actor, facility) is not True:
            raise PermissionError("The facility margin override requires current authority.")
        quote = coverage_quote(economics, override.margin, len(dates))

    counts = Counter(day.month for day in dates)
    months = tuple(
        MonthlyProjection(m, counts[m], _display(economics.exact_cost * counts[m]),
                          quote.per_round * counts[m], quote.monthly)
        for m in range(1, 13)
    )
    return Projection(facility, version, source, reservation, calendar, default_margin, override,
                      dates, economics, quote, months)
