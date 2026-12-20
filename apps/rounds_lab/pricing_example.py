"""Management-only coverage exercise with fictional costs and full calendar years."""
from calendar import month_name

from components import button, choice, dropdown, grid, line, metric, panel, title, toolbar
from open_practice.coverage_pricing import Calendar, MarginOverride, Reservation, simulate_coverage

MARGINS = {str(n): f"{n}%" for n in range(100)}
YEARS = {"2027": "2027", "2030": "2030"}
CLOSURES = {"none": "All Tuesdays", "first": "Skip first Tuesday"}
PRACTICE_RATE = "practice"
RESERVED = Reservation(120, 40, 20, 120, 15, 30)


class PricingExample:
    def __init__(self):
        self.year = "2027"
        self.closure = "none"
        self.override = None
        self.version = 1

    def update(self, lab, action, fields):
        if action != "calculate":
            raise PermissionError
        year = choice(fields, "year", YEARS)
        closure = choice(fields, "closure", CLOSURES)
        margin = int(choice(fields, "margin", MARGINS))
        rate = choice(fields, "rate", (*MARGINS, PRACTICE_RATE))
        grant = lab.access("staff", "manage_coverage")
        self.override = (None if rate == PRACTICE_RATE else
                         MarginOverride(int(rate), grant.id, "Oak Terrace comparison"))
        self.year, self.closure, lab.margin = year, closure, margin
        self.version += 1

    def projection(self, lab):
        grant = lab.access("staff", "manage_coverage")
        calendar = Calendar(int(self.year))
        if self.closure == "first":
            calendar = Calendar(calendar.year, excluded=(calendar.dates[0],))
        if self.override and self.override.actor != grant.id:
            self.override = None
            self.version += 1
        return simulate_coverage(
            RESERVED, calendar, lab.margin, facility="B", version=self.version,
            source="Sample provider costs", override=self.override,
            authorize=lambda actor, site: site == "B" and lab.access("staff", "manage_coverage").id == actor,
        )


def _alternative(label, unit, annual, profit):
    return panel(label, metric("Fee", f"${unit:,.2f}")
                 + line("Annual fees", f"${annual:,.2f}")
                 + line("Annual operating profit", f"${profit:,.2f}"))


def pricing(lab):
    example = lab.operations.pricing
    result = example.projection(lab)
    rate = str(result.override.margin) if result.override else PRACTICE_RATE
    controls = (dropdown("year", "Calendar year", YEARS, example.year)
                + dropdown("closure", "Coverage dates", CLOSURES, example.closure)
                + dropdown("margin", "Practice margin", MARGINS, str(lab.margin))
                + dropdown("rate", "Oak Terrace margin",
                           {PRACTICE_RATE: "Use practice margin", **MARGINS}, rate)
                + button("Compare fees", "calculate"))
    quote = result.quote
    alternatives = (_alternative("Per round", quote.per_round, quote.round_fees, result.round_profit)
                    + _alternative("Flat monthly retainer", quote.monthly, quote.retainer_fees,
                                   result.retainer_profit))
    months = "".join(line(f"{month_name[m.month]} · {m.rounds} rounds",
                          f"${m.round_fees:,.2f} or ${m.retainer_fees:,.2f}") for m in result.months)
    return (title("Oak Terrace · Internal simulation", "Coverage pricing",
                  "Compare two ways to reserve every Tuesday with zero patient visits. "
                  "No clinical receipts, contract activation or invoices are included.")
            + toolbar(controls)
            + f"<h2>{result.rounds} rounds · {result.margin}% target margin</h2>"
            + grid(alternatives)
            + grid(panel("Reserved time and costs",
                         line("On site", "120 min") + line("Driving", "40 min") + line("Setup", "20 min")
                         + line("Provider time at $120/hr", "$360.00") + line("Vehicle", "$15.00")
                         + line("Allocated overhead", "$30.00") + line("Cost per round", f"${result.cost:,.2f}")
                         + line("Annual cost", f"${result.annual_cost:,.2f}")
                         + line("Annual rounding difference", f"${result.rounding_difference:,.2f}")
                         + "<p>Each fee rounds up to cents. The difference compares annual "
                           "per-round fees with annual retainer fees.</p>")
                   + panel("Monthly cost to Oak Terrace", months)))
