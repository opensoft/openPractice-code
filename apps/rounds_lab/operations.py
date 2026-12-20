"""Synthetic practice activities. No delivery, calendars, charts or billing adapters."""
from datetime import timedelta

from billing_example import BillingExample
from estimate_example import DurationExample
from pricing_example import PricingExample
from representatives import Representatives

from open_practice.patient_portal.relationships import Relationships
from open_practice.rounds_session import RoundsSession, Visit
from open_practice.territories import Prospect, Shift, Window, compare_prospects, coverage

STAFF_TOOLS = {
    "provider": ("conduct_rounds", "Provider rounds"),
    "representatives": ("review", "Caregiver access"),
    "relationships": ("manage_relationships", "Relationships"),
    "territories": ("manage_coverage", "Territories"),
    "estimates": ("conduct_rounds", "Visit estimates"),
    "billing": ("manage_billing", "Billing visibility"),
    "pricing": ("manage_coverage", "Coverage pricing"),
}
MAPLE = "Maple House"
FOLLOW_UP = "sample-follow-up"


def can_coordinate(grant):
    return (grant.kind == "facility" and grant.site == "B" and grant.subject == "operator-B"
            and {"roster", "coordinate"} <= grant.operations)


def territory_example(hire):
    days = ("Mon", "Wed")
    windows = [Window("North", day, "rounds", 960, 720, gap_start=540) for day in days]
    windows.extend(Window(area, "Fri", "rounds", 240, 480) for area in ("South", "East", "West"))
    shifts = [Shift("North", day, "rounds", 510, 810, 30, 30) for day in days] if hire else []
    return coverage(windows, shifts)


def prospects(maple_active):
    options = (Prospect("maple", MAPLE, 5, 2, 15, 5, 10, 20),
               Prospect("park", "Park View", 25, 2, 15, 5, 10, 20))
    return compare_prospects(options, spare=60, hourly_cost=120, net_per_visit=110,
                             active=("maple",) if maple_active else (), combined_detour=28)


class Operations:
    """Per-walkthrough examples with separate staff duties and a site coordinator."""

    def __init__(self, lab, practice, now):
        self.lab = lab
        self.practice = practice
        self.hire = False
        self.admission = now - timedelta(days=30)
        self.billing = BillingExample(lab, practice, now)
        self.duration = DurationExample(lab, practice, now)
        self.pricing = PricingExample()
        self.representatives = Representatives(practice, now)
        # Eight existing appointments, separate from the incoming request list.
        visits = [Visit(f"v{i}", f"B{i}", status="wrapped") for i in range(1, 6)]
        visits.extend((Visit("v6", "B6", status="seen"), Visit("v7", "B7"),
                       Visit("v8", "B8", ready=False)))
        self.rounds = RoundsSession(practice, "B", visits, authorize=self._can_visit)
        self.crm = Relationships(practice, clock=lambda: lab.now, permitted=self._permitted)
        self.crm.register_patient("child", guarantor="parent", authority="sample-registration")
        self.crm.prospect("operator", stage="negotiation", authority="sample-lead")

    def check_readiness(self):
        grant = self.lab.access("facility", "coordinate")
        if not can_coordinate(grant):
            raise PermissionError
        return grant

    def _visit_grant(self, role):
        if role == "facility":
            return self.check_readiness()
        if role == "clinician":
            return self.lab.access("staff", "conduct_rounds")
        raise PermissionError

    def _can_visit(self, actor, practice, site, role, resident):
        if (actor, practice, site) != (self.lab.actor, self.practice, "B"):
            return False
        try:
            grant = self._visit_grant(role)
            admitted = self.lab.roster.service_start(practice, "operator-B", site, resident)
            return admitted == self.admission and grant == self._visit_grant(role)
        except PermissionError:
            return False

    def _permitted(self, practice, party, authority):
        grant = self.lab.access("staff", "manage_relationships")
        return (practice, party, authority) == (self.practice, "child", grant.id)

    def act(self, action, fields):
        page, actor = self.lab.page, self.lab.actor
        verb, _, ref = action.partition("-")
        if page == "readiness":
            self.check_readiness()
            if verb not in ("ready", "away"):
                raise PermissionError
            self.rounds.set_ready(actor, ref, verb == "ready")
            return
        if page == "finance":
            self.billing.facility_action(action)
            return
        grant = self.lab.access("staff", STAFF_TOOLS[page][0])
        if page == "representatives":
            self.representatives.act(action)
        elif page == "billing":
            self.billing.configure(action, fields)
        elif page == "pricing":
            self.pricing.update(self.lab, action, fields)
        elif page == "estimates":
            self.duration.update(action)
        elif page == "provider":
            self._visit(actor, action, verb, ref, fields)
        elif page == "relationships":
            self._relationship(action, grant)
        elif page == "territories" and action == "hire":
            self.hire = not self.hire
        else:
            raise PermissionError

    def _visit(self, actor, action, verb, ref, fields):
        commands = {"start": self.rounds.start, "end": self.rounds.end,
                    "wrap": self.rounds.wrap, "skip": self.rounds.skip}
        if verb in commands:
            commands[verb](actor, ref)
        elif action == "close":
            reasons = {}
            for visit in self.rounds.clinician_view(actor):
                if visit.status == "skipped":
                    reason = fields.get("reason-" + visit.reference, [])
                    if len(reason) != 1 or reason[0] not in ("Unavailable", "Requested another day"):
                        raise ValueError
                    reasons[visit.reference] = reason[0]
            self.rounds.close(actor, owner="Dr. Lee", missed=reasons)
        else:
            raise PermissionError

    def _relationship(self, action, grant):
        if action == "onboard":
            self.lab.access("staff", "review")
            self.crm.onboard("operator", "maple", confirmed=True, starts_at=self.lab.now, authority=grant.id)
        elif action == "queue" and self.crm.status(FOLLOW_UP) is None:
            self.crm.authorize_follow_up(FOLLOW_UP, "child", verified_link="sample-match",
                                         authority=grant.id, expires_at=self.lab.now + timedelta(days=1))
            self.crm.attempt(FOLLOW_UP, online=False)
        elif self.crm.status(FOLLOW_UP) is None:
            raise PermissionError
        elif action == "withdraw":
            self.crm.withdraw(FOLLOW_UP)
        elif action == "retry":
            self.crm.attempt(FOLLOW_UP, online=True)
        else:
            raise PermissionError
