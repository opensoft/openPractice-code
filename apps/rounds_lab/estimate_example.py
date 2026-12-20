"""Apply a duration decision to one existing request in a synthetic preview."""
from dataclasses import replace
from datetime import timedelta

from components import button, grid, line, metric, panel, title
from open_practice.scheduling_facts import DurationFact, Link, Source, resolve_duration

ROUTES = {
    "chart": "Current openChart estimate",
    "stale": "Stale openHealthHub estimate",
    "denied": "Unapproved hub route",
    "offline": "Connectors off",
}


class DurationExample:
    def __init__(self, lab, practice, now):
        self.lab = lab
        self.practice = practice
        self.admitted = lab.original_period("A", "A1").start
        self.observed = now
        self.route = None
        self.override = None

    def _check_service(self):
        if self.lab.roster.service_start(self.practice, "operator-A", "A", "A1") != self.admitted:
            raise PermissionError

    def _check_provider(self):
        self.lab.access("staff", "conduct_rounds")
        self._check_service()
        self.lab.access("staff", "conduct_rounds")

    def update(self, action):
        self._check_provider()
        if action in ROUTES:
            self.route = action
        elif action == "override":
            self.override = 30
        elif action == "clear":
            self.override = None
        elif action == "restore":
            self.route = self.override = None
        else:
            raise PermissionError

    def decision(self):
        self._check_service()
        if not self.route and self.override is None:
            return None
        chart = self.route == "chart"
        source = Source(self.practice, "A", "A1", "openChart" if chart else "openHealthHub",
                        "openChart" if chart else "facility-ehr")
        fact = None
        if self.route in ("chart", "stale", "denied"):
            age = timedelta(days=2 if self.route == "stale" else 0)
            fact = DurationFact(source, 2, self.observed - age, 20 if chart else 15)

        def current():
            self._check_service()
            return Link(source, revision=2, verified=True, approved=self.route in ("chart", "stale"))

        result = resolve_duration(self.practice, "A", "A1", fact, current=current,
                                  now=self.lab.now, max_age=timedelta(days=1), override=self.override)
        self._check_service()
        return result

    def apply(self, needs):
        if self.route is None and self.override is None:
            return needs
        original = self.lab.original_period("A", "A1")
        if self.lab.roster.service_start(self.practice, "operator-A", "A", "A1") != original.start:
            return needs
        result = self.decision()
        return tuple(replace(n, minutes=result.minutes)
                     if (n.patient, n.reference, n.day) == ("A1", "checkup", None) else n
                     for n in needs)

    def review(self):
        self._check_provider()
        result = self.decision()
        self._check_provider()
        return result


def duration_review(lab):
    example = lab.operations.duration
    decision = example.review()
    minutes = decision.minutes if decision else lab.need("A1").minutes
    duration = f"{minutes} min" if minutes else "Review needed"
    reason = decision.reason if decision else "Using the original practice estimate."
    override = (button("Clear override", "clear", "secondary") if example.override
                else button("Set 30-minute override", "override"))
    options = "".join(button(label, action, "tile") for action, label in ROUTES.items())
    return (title("Willow Court · Provider", "Visit estimates",
                  "Try a scheduling input for resident A1. The roster and route preview use the result. "
                  "The original request and appointments stay unchanged.")
            + grid(panel("Checkup", metric("Time for planning", duration)
                         + line("Source", ROUTES.get(example.route, "Practice"))
                         + f"<p>{reason}</p>" + override + button("Reset example", "restore", "link"))
                   + panel("Sample inputs", "<p>Try a current 20-minute estimate or a 15-minute "
                           "estimate observed two days ago. The freshness limit is 24 hours.</p>"
                           + options + '<p class="note">No chart or hub is contacted.</p>')))
