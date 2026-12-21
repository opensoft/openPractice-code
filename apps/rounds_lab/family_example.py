"""Sample clinic schedule and explicit family search preferences."""
from dataclasses import dataclass
from datetime import datetime, time, timedelta, timezone

from components import choice, dropdown
from open_practice.clinic_capacity import clinic_windows
from open_practice.group_scheduling import Visit, Window


RIVERA = "Dr. Rivera"
CLINIC = "clinic"
STANDARD = "standard"
EXTENDED = "extended"
ROOM = "consultation room"
DATE_CHOICES = {"today": "Monday, January 4", "next": "Monday, January 11", "either": "Either Monday"}
TIME_CHOICES = {"all": "Any time", "morning": "Before noon", "afternoon": "Noon or later"}
ORDER = "listed"


@dataclass(frozen=True)
class Preferences:
    day: str = "today"
    time: str = "all"
    provider: str = "rivera"
    first: str = ORDER
    visits: tuple[Visit, ...] = ()
    revise_first: bool = False


class Clinic:
    def __init__(self, today, next_day, standing):
        self.today, self.next_day, self.standing = today, next_day, standing
        self._references = {}
        self.saved = Preferences()

    def reset(self):
        self.saved = Preferences()

    def remember(self, visits, grants):
        # Index references, never a copy of the visit time or cancellation state.
        by_patient = {grant.subject: grant for grant in grants}
        for visit in visits:
            self._references.setdefault(by_patient[visit.patient], set()).add(visit.reference)

    @staticmethod
    def can_view(grant):
        return grant.kind == "patient" and {"view", "schedule"} <= grant.operations

    def next_visit(self, lab):
        selection = lab.selection
        grant = lab.access("patient", "view")
        if not self.can_view(grant):
            raise PermissionError
        upcoming = []
        for reference in self._references.get(grant, ()):
            visit = lab.schedule.current_appointment(lab.actor, reference)
            if visit.patient != grant.subject or visit.site != CLINIC:
                raise PermissionError
            start = datetime.combine(visit.day, time.min, timezone.utc) + timedelta(minutes=visit.start)
            if not visit.cancelled and start >= lab.now:
                upcoming.append(visit)
        if selection != lab.selection or lab.access("patient", "view") != grant:
            raise PermissionError
        return grant.subject, min(upcoming, key=lambda v: (v.day, v.start, v.reference), default=None)

    def providers(self):
        return {"rivera": RIVERA, "lee": self.standing.provider, "any": "Any eligible provider"}

    def windows(self):
        reserved = self.standing.reserved()
        sessions = []
        for day in (self.today, self.next_day):
            for provider, start in ((RIVERA, 540), (self.standing.provider, 720)):
                if (provider, day) not in self.standing.leave:
                    sessions.append(Window(day, CLINIC, provider, start, start + 180,
                                           (STANDARD, EXTENDED), (ROOM,)))
            if (self.standing.provider, day) not in self.standing.leave:
                sessions.append(Window(day, CLINIC, self.standing.provider, 540, 720))
        return clinic_windows(sessions, reserved)

    def search(self, lab, refs, family, fields):
        dates = _pick(fields, "date", DATE_CHOICES, "today")
        period = _pick(fields, "time", TIME_CHOICES, "all")
        provider = _pick(fields, "provider", self.providers(), "rivera")
        first = _pick(fields, "first", (ORDER, *lab.patients()), ORDER)
        visits = tuple(_visit(ref, family[ref][1], fields) for ref in refs)
        if first != ORDER and first not in refs:
            self.saved = Preferences(dates, period, provider, ORDER, visits, revise_first=True)
            raise ValueError("Choose a first visit from the selected people.")
        blocks = lab.schedule.family_options(
            lab.actor, CLINIC, visits,
            day=self.next_day if dates == "next" else self.today,
            through=self.next_day if dates != "today" else self.today,
            earliest=720 if period == "afternoon" else 540,
            latest=720 if period == "morning" else 900,
            provider=None if provider == "any" else self.providers()[provider],
            first_patient=None if first == ORDER else first,
        )

        self.saved = Preferences(dates, period, provider, first, visits)
        return blocks

    def preferences(self, patients):
        order = {ORDER: "In the order shown", **patients}
        warning = ("<p>Choose someone you checked to go first, or keep the order shown.</p>"
                   if self.saved.revise_first else "")
        return (warning + dropdown("first", "Who goes first?", order, self.saved.first)
                + dropdown("date", "Appointment day", DATE_CHOICES, self.saved.day)
                + dropdown("time", "Time of day", TIME_CHOICES, self.saved.time)
                + dropdown("provider", "Provider", self.providers(), self.saved.provider))


def _pick(fields, key, allowed, default):
    return choice(fields, key, allowed) if key in fields else default


def visit_types(minutes):
    return {STANDARD: f"Standard · {minutes} min", EXTENDED: f"Extended · {minutes + 10} min"}


def _visit(ref, minutes, fields):
    kind = _pick(fields, "visit-" + ref, visit_types(minutes), STANDARD)
    return Visit(ref, minutes + 10, kind, (ROOM,)) if kind == EXTENDED else Visit(ref, minutes)
