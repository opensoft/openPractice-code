"""Local exercise only. All people, access decisions and costs are fictional."""
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from itertools import pairwise
from uuid import uuid4

from billing_example import can_view_finance
from components import choice
from day_example import OPEN_DAY, SITE_DAY, STAFF_DAY, RoundDay
from operations import STAFF_TOOLS, Operations, can_coordinate
from planning import forecast_duration, forecast_examples, split_requests
from pricing_example import MARGINS
from family_example import Clinic
from friday_example import FridayRound
from published_example import WednesdayRound
from standing_example import StandingRounds
from visit_prep import Preparation

from open_practice import group_scheduling as groups
from open_practice import parallel_rounds as parallel
from open_practice import rounds_simulator as sim
from open_practice.rebalance import RebalanceReview, WeekInputs
from open_practice.rounds_eligibility import Credential, Equipment, assess
from open_practice.recurring_rounds import Pattern, preview_recurring
from open_practice.patient_portal.accounts import Member, PortalAccounts
from open_practice.patient_portal.family_intake import Answers, family_forms, review_family
from open_practice.patient_portal.family_search import FamilySearch
from open_practice.patient_portal.roster import FacilityRoster, ServicePeriod

PRACTICE = "Cedar Grove"
ACTOR = "maya-demo"
DAY = date(2027, 1, 4)
NEXT_DAY = DAY + timedelta(days=7)
NOW = datetime(2027, 1, 4, 8, tzinfo=timezone.utc)
DATED = {"expiry": "Next Monday · credential expires", "backup": "Next Monday · approved substitute",
         "scanner": "Next Monday · one shared scanner", "leave": "Next Monday · substitute on leave"}
SCENARIOS = {"both": "Both clinicians", "solo": "Limit to one clinician",
             "callout": "One clinician calls out", "shared": "One shared assistant", **DATED}
CHOI = "Dr. Choi"
KIM = "Dr. Kim"
LEE = "Dr. Lee"
FAMILY = {"maya": ("Maya", 30), "nia": ("Nia", 20), "eli": ("Eli", 20), "theo": ("Theo", 20)}
SITES = {"A": "Willow Court", "B": "Oak Terrace", "C": "Pine House"}
ROSTERS = {site: tuple(f"{site}{i}" for i in range(1, 9 if site == "B" else 6)) for site in SITES}

CADENCES = {
    "Monday, Wednesday and Friday": Pattern(DAY, (0, 2, 4), count=6, min_days=2),
    "Monday and Wednesday": Pattern(DAY, (0, 2), count=4, min_days=2),
    "Every fourth Monday": Pattern(DAY, (0,), every_weeks=4, count=3),
}

# Independently reviewed synthetic observations for a weekday morning.
TRAVEL = {
    ("home", "A"): 10, ("home", "B"): 20, ("home", "C"): 15,
    ("office", "A"): 25, ("office", "B"): 15, ("office", "C"): 10,
    ("A", "B"): 10, ("B", "C"): 10, ("A", "C"): 20,
    ("C", "B"): 15, ("B", "A"): 15, ("C", "A"): 20,
    ("A", "office"): 20, ("B", "office"): 20, ("C", "office"): 15,
    ("A", "home"): 10, ("B", "home"): 18, ("C", "home"): 25,
}


def _team_inputs(scenario):
    """One synthetic site with 30 minutes reserved at each end of each shift."""
    clinicians = (
        parallel.Clinician(CHOI, 540, 720, 30, 30, confirmed=scenario != "callout"),
        parallel.Clinician(LEE, 540, 660, 30, 30),
        parallel.Clinician(KIM, 540, 720, 30, 30, confirmed=False),
        parallel.Clinician("Dr. Patel", 540, 720, 30, 30, eligible=False),
    )
    required = ("assistant",) if scenario == "shared" else ()
    visits = [parallel.Need(f"Resident {n}", 15 if n <= 6 else 30, resources=required)
              for n in range(1, 10)]
    return clinicians, visits


def dated_team(scenario):
    if scenario not in DATED:
        raise ValueError
    clinicians, visits = _team_inputs("both")
    prior = parallel.preview(clinicians, visits)
    roster = [replace(c, confirmed=True) if c.provider == KIM else c for c in clinicians]
    terms = (PRACTICE, "A", "rounds")
    credentials = [Credential(*terms, CHOI, DAY, expires=NEXT_DAY),
                   Credential(*terms, LEE, DAY), Credential(*terms, KIM, NEXT_DAY)]
    permissions = {a.id: (KIM,) for a in prior.assignments if a.provider == CHOI}
    equipment = ()
    if scenario == "scanner":
        visits = [replace(v, resources=("scanner",)) for v in visits]
        equipment = (Equipment(PRACTICE, "A", NEXT_DAY, "scanner", 570, 690),)
    return assess(PRACTICE, "A", NEXT_DAY, "rounds", roster, visits, credentials, prior=prior,
                  substitutes=permissions if scenario != "expiry" else {},
                  leave=((KIM, NEXT_DAY),) if scenario == "leave" else (), equipment=equipment)


def team_example(scenario):
    clinicians, visits = _team_inputs(scenario)
    return parallel.preview(clinicians, visits, cap=1 if scenario == "solo" else None,
                            resources={"assistant": ((570, 690),)})


def weekly_inputs(revision, new_booking, estimates):
    """Two sample half-days independent of the roster."""
    sites = ("E1", "E2", "W1", "W2")
    block = sim.Block("doc", 180, "office", "office", frozenset(sites), buffer=15)
    visits = [sim.Visit("visit-" + s, s, 30) for s in sites]
    points = (*sites, "office")
    travel = {(a, b): 15 if "office" in (a, b) else 5 if a[0] == b[0] else 35
              for a in points for b in points if a != b}
    if estimates:
        travel["E1", "W1"] = estimates["east_west"].minutes
    protected = ("E1",)
    if new_booking:
        visits.append(sim.Visit("new-booking", "W2", 15))
        protected += ("W2",)
    return WeekInputs(block, block, visits, travel, dict.fromkeys(sites, 5),
                      (("E1", "W1"), ("E2", "W2")), protected=protected, revision=revision)


def selected(values, allowed):
    if not values or len(set(values)) != len(values) or not set(values) <= set(allowed):
        raise PermissionError("Choose an available entry.")
    return tuple(ref for ref in allowed if ref in values)


class Lab:
    """One anonymous sandbox. No adapter to a live identity, calendar or chart."""

    def __init__(self):
        self.page = "welcome"
        self.actor = ACTOR
        self.session = None
        self.selection = None
        self.now = NOW
        self.store = PortalAccounts(clock=lambda: self.now)
        self.invite = self.store.invite_patient(
            ACTOR, PRACTICE, "maya", operations={"view", "schedule"}, expires_at=NOW + timedelta(hours=1))
        self.roster = FacilityRoster(clock=lambda: self.now)
        self.revision = 1
        self.new_booking = False
        self.estimates = forecast_examples(PRACTICE, NOW)
        self.use_history = False
        self.board = RebalanceReview(PRACTICE, authorize=self.can_review,
                                     read=lambda practice, week: weekly_inputs(
                                         self.revision, self.new_booking, self.active_estimates()))
        self.site = "A"
        self.friday = False
        self.transferred = False
        self.held = ()
        self.scenario = "both"
        self.moving = False
        self.pending = {}
        self.intake_answers = {}
        self.booked = []
        self.preview = ()
        self.booking_grants = ()
        self.options = ()
        self.minutes, self.margin = 180, 25
        self.start, self.end = "home", "office"
        self.standing = StandingRounds(self, PRACTICE, LEE, NEXT_DAY, CADENCES)
        self.clinic = Clinic(DAY, NEXT_DAY, self.standing)
        self.search = FamilySearch(self.store, PRACTICE)
        self.schedule = groups.GroupSchedule(
            PRACTICE, authorize=self.authorized,
            service_start=lambda site, resident: self.roster.service_start(
                PRACTICE, "operator-" + site, site, resident),
            windows=self.clinic.windows,
        )
        # A previous shift has already requested seven visits at three sites.
        for site, count in zip(SITES, (3, 2, 2)):
            operations = {"roster", "schedule"}
            if site in ("A", "B"):
                operations.add("coordinate")
            if site == "B":
                operations.add("finance")
            self.store.add_login(ACTOR, PRACTICE, "facility", "operator-" + site,
                                 site=site, evidence="fixture-membership-" + site, operations=operations)
            for resident in ROSTERS[site]:
                self.roster.admit("admit-" + resident, self.original_period(site, resident))
            self.schedule.add_to_rounds("prior-shift", site, [
                self.need(resident) for resident in ROSTERS[site][:count]
            ])
        clinician = self.store.add_login(
            ACTOR, PRACTICE, "staff", "employee", evidence="fixture-assignment",
            operations={"schedule", "review", "manage_coverage", "conduct_rounds",
                        "manage_relationships", "manage_billing"})
        self.operations = Operations(self, PRACTICE, NOW)
        self.prep = Preparation(self, PRACTICE)
        self.wednesday = WednesdayRound(self, PRACTICE, CHOI, DAY + timedelta(days=2))
        self.relief = FridayRound(self, PRACTICE, DAY + timedelta(days=4))
        self.round_day = RoundDay(self, clinician)

    @staticmethod
    def original_period(site, resident):
        return ServicePeriod(PRACTICE, "operator-" + site, site, resident, NOW - timedelta(days=30))

    def transfer_is_busy(self):
        desk = self.round_day.onsite
        return bool(desk and desk.active and desk.bookings[desk.active.reference].resident == "A4")

    def simulate_transfer(self):
        self.access("staff", "review")
        if self.transferred or self.transfer_is_busy():
            raise ValueError
        held = tuple(r for r in self.requests("A") if r.patient == "A4")
        self.roster.transfer("transfer-A4", self.original_period("A", "A4"),
                             "operator-B", "B", at=NOW)
        self.held = held
        self.transferred = True

    @staticmethod
    def need(resident):
        minutes = sim.learned_minutes([14, 15, 16], default=20) if resident[-1] != "5" else None
        return groups.Need(resident, "checkup", minutes)

    def patients(self, operation="schedule"):
        return [g.subject for g in self.session.my_accounts()
                if g.kind == "patient" and g.practice == PRACTICE
                and (operation is None or operation in g.operations)]

    def access(self, kind, operation="schedule"):
        grant = self.session.require(self.selection, operation)
        if grant.kind != kind or grant.practice != PRACTICE:
            raise PermissionError
        return grant

    def authorized(self, actor, site, patient):
        if actor == "prior-shift":
            return self.session is None and self.roster.serves(PRACTICE, "operator-" + site, site, patient)
        if actor != self.actor or not self.session:
            return False
        try:
            grant = self.session.require(self.selection, "schedule")
            if grant.practice != PRACTICE:
                return False
            if site == "clinic":
                return grant.kind == "patient" and self._can_book(patient)
            if grant.kind == "staff":
                return self.roster.serves(PRACTICE, "operator-" + site, site, patient)
            if grant.kind != "facility" or grant.site != site:
                return False
            self.roster.require_resident(self.session, self.selection, patient)
            return True
        except PermissionError:
            return False

    def _can_book(self, patient):
        current, = self.session.require_patients(PRACTICE, (patient,), "schedule", selection=self.selection)
        return self.page != "options" or current in self.preview

    def requests(self, site):
        grant = self.session.require(self.selection, "schedule")
        if grant.kind != "staff" and self.access("facility", "roster").site != site:
            raise PermissionError
        needs = self.schedule.demand(self.actor, site)
        if site == "A":
            needs = self.operations.duration.apply(needs)
            needs = self.wednesday.outstanding(needs)
        if self.session.require(self.selection, "schedule") != grant:
            raise PermissionError
        return needs

    def active_estimates(self):
        return self.estimates if self.use_history else {}

    def route_requests(self, site):
        # The undated route example cannot dispatch a dated clinician request.
        return tuple(n for n in self.requests(site) if n.day is None and n.provider is None)

    def routes(self, *, learned=None):
        return self.route_preview(learned=learned)[0]

    def route_preview(self, *, learned=None):
        selection = self.selection
        grant = self.access("staff")
        if learned is None:
            learned = self.use_history
        forecasts = self.estimates if learned else {}
        # Fixture resident references are site-specific. A resident can have
        # several distinct requests, each of which consumes time independently.
        counts = {}
        visits = []
        for site in SITES:
            for need in self.route_requests(site):
                number = counts[need.patient] = counts.get(need.patient, 0) + 1
                label = need.patient if number == 1 else f"{need.patient} · request {number}"
                minutes = forecast_duration(need, forecasts)
                visits.append(sim.Visit(label, site, minutes))
        block = sim.Block("Dr. Choi", self.minutes, self.start, self.end,
                          frozenset(SITES), buffer=15)
        travel, setup = TRAVEL.copy(), dict.fromkeys(SITES, 5)
        if forecasts:
            travel["home", "A"] = forecasts["drive"].minutes
            setup["A"] = forecasts["setup"].minutes
        result = sim.simulate(block, visits, travel, setup,
                              required=tuple(SITES), baseline=("C", "B", "A"))
        if self.selection != selection or self.access("staff") != grant:
            raise PermissionError
        if result.best is None:
            return result, ()
        points = (block.start, *result.best.order, block.end)
        return result, tuple((a, b, travel[a, b]) for a, b in pairwise(points))

    def open_account(self, role, site=None, tool=None):
        candidates = (g for g in self.session.my_accounts()
                      if g.kind == role and g.practice == PRACTICE and g.site == site)
        if tool in ("readiness", "finance"):
            allowed = can_coordinate if tool == "readiness" else can_view_finance
            grant = next((g for g in candidates if allowed(g)), None)
        else:
            required = {"roster", "schedule"} if role == "facility" else {"schedule"}
            if tool:
                required = {STAFF_TOOLS[tool][0]}
            grant = next((g for g in candidates if required <= g.operations), None)
        if not grant:
            raise PermissionError
        self.selection = self.session.switch(grant.id)
        if tool == "finance":
            self.operations.billing.enter_finance(grant)
        self.page = tool or {"patient": "family", "facility": "roster", "staff": "planner"}[role]

    def check_preview(self, visits):
        self._check_grants(visits, self.preview, self.selection)

    def _check_grants(self, visits, original, selection):
        current = self.session.require_patients(
            PRACTICE, [v.patient for v in visits], "schedule", selection=selection)
        if any(grant not in original for grant in current):
            raise PermissionError

    def latest_visits(self):
        # A later search may have a different selection or new grants.
        selection = self.selection
        active = set(self.session.my_accounts())
        visible = {grant.subject for grant in self.booking_grants if grant in active}
        visits = [a for a in self.booked if a.patient in visible and not a.cancelled
                  and self.schedule.current_appointment(self.actor, a.reference) == a]
        if visits:
            self._check_grants(visits, self.booking_grants, selection)
        return visits

    def visible_bookings(self):
        visits = self.latest_visits()
        if not visits:
            raise PermissionError
        return visits

    def act(self, action, fields):
        if not self.session:
            self._login(action)
        elif action == "logout":
            self.session.logout()
            self.__init__()
        elif action == "accounts":
            self.search.cancel()
            self.clinic.reset()
            self.page, self.selection, self.options = "accounts", None, ()
        elif self.page == "accounts":
            self._choose_account(action)
        elif self.page in STAFF_TOOLS or self.page in ("readiness", "finance"):
            self.operations.act(action, fields)
        elif self.page == "roster" and action == "readiness":
            self.operations.check_readiness()
            self.page = "readiness"
        elif self.page in ("add", "review"):
            self._intake(action, fields)
        elif self.page == "prepare":
            self.prep.act(action, fields)
        elif self.page == "family":
            self._family_start(action, fields)
        elif self.page in ("options", "confirmed"):
            self._family_booking(action, fields)
        else:
            self._rounds_page(action, fields)

    def _planner_action(self, action, fields):
        if action == "publication":
            self.wednesday.enter_provider()
        elif action == "standing":
            self.standing.staff_action(action)
        elif action == "transfer":
            self.simulate_transfer()
        elif action in ("split", "timing", "team"):
            self.access("staff")
            self.page = action
        elif action == "week":
            self._week(action)
        else:
            self._rounds(action, fields)

    def _rounds_page(self, action, fields):
        if self.page in (STAFF_DAY, SITE_DAY):
            self.round_day.act(action, fields)
        elif action == OPEN_DAY:
            self.round_day.open()
        elif self.page == "planner":
            self._planner_action(action, fields)
        elif self.page == "standing":
            self.standing.staff_action(action)
        elif self.page == "confirm-series":
            self.standing.decide(action)
        elif self.page == "friday" or (self.page == "publication" and action == "friday"):
            self.relief.staff_action(action)
        elif self.page in ("publication", "calendar"):
            self.wednesday.act(action, fields)
        elif self.page == "roster":
            self._roster_action(action, fields)
        elif self.page in ("split", "timing"):
            self._planning(action, fields)
        elif self.page == "team":
            self._compare_team(action, fields)
        elif self.page == "week":
            self._week(action)
        elif self.page == "series":
            self._series(action, fields)
        else:
            raise PermissionError

    def _roster_action(self, action, fields):
        if action == "calendar":
            self.wednesday.enter_calendar()
        elif action == "series":
            self._series(action, fields)
        else:
            self._rounds(action, fields)

    def _login(self, action):
        if self.page == "welcome" and action == "login":
            self.page = "login"
            return
        if self.page == "login" and action == "signup":
            self.page = "verify"
            return
        if self.page == "verify" and action == "verify":
            # New principals have no staff, facility or patient grants.
            self.actor = "new-parent"
            self.page = "verified"
            return
        if self.page in ("login", "verified") and action == "signin":
            self.session = self.store.sign_in(self.actor, verified=True)
            self.page = "accounts"
            return
        raise PermissionError

    def _choose_account(self, action):
        if action == "pending" and self.pending:
            self.page = "review"
        elif action == "add" and "patient" in self.session.add_choices() and self.unregistered():
            self.page = "add"
        elif action == "family":
            self.open_account("patient")
        elif action.startswith("next-"):
            self._open_next_visit(action.removeprefix("next-"))
        elif action == "planner":
            self.open_account("staff")
        elif action in STAFF_TOOLS:
            self.open_account("staff", tool=action)
        elif action in ("readiness", "finance"):
            self.open_account("facility", "B", tool=action)
        elif action.startswith("site-"):
            self.open_account("facility", action[5:])
        else:
            raise PermissionError

    def _open_next_visit(self, person):
        for grant in self.session.my_accounts():
            if grant.practice == PRACTICE and grant.subject == person and self.clinic.can_view(grant):
                self.selection = self.session.switch(grant.id)
                self.page = "next-visit"
                return
        raise PermissionError

    def _intake(self, action, fields):
        if self.page == "add" and action == "register":
            refs = selected(fields.get("person"), self.unregistered())
            members = [Member(p, "self" if p == "maya" else "dependent") for p in refs]
            forms = self._household(members, fields)
            receipts = self.session.register_family(PRACTICE, uuid4().hex, forms)
            self.pending.update(zip(refs, receipts))
            self.intake_answers.update({form.ref: form.answers for form in forms})
            self.page = "review"
        elif self.page == "add" and action == "link" and "maya" in self.unregistered():
            self.pending["maya"] = self.session.request_link(PRACTICE, uuid4().hex, "sample-match-form")
            self.page = "review"
        elif self.page == "add" and action == "invite" and "maya" in self.unregistered():
            # Only the returning fixture has an independent match and an invitation.
            self.store.accept_invitation(self.session, self.invite, actor=ACTOR, practice=PRACTICE,
                                         patient_id="maya", evidence="fixture-invitation-match")
            self.invite = None
            self.page = "accounts"
        elif self.page == "review" and action in ("review", "partial"):
            self._practice_review(action, fields)
        else:
            raise PermissionError

    @staticmethod
    def _household(members, fields):
        defaults = None
        if "reuse" in fields:
            choice(fields, "reuse", ("confirmed",))
            defaults = Answers(contact="home", guarantor="guardian", confirmed=True)
        overrides = {}
        if "contact" in fields:
            ref = choice(fields, "contact", ["none", *(m.ref for m in members)])
            if ref != "none":
                overrides[ref] = Answers(contact="separate", confirmed=True)
        return family_forms(members, defaults=defaults, overrides=overrides)

    def _practice_review(self, action, fields):
        # Separate simulated reviewer. Only reviewed forms receive proof.
        held = None
        if action == "partial":
            if len(self.pending) < 2:
                raise ValueError
            held = choice(fields, "hold", self.pending)
        evidence = {receipt: "fixture-" + receipt for subject, receipt in self.pending.items()
                    if subject != held}
        remaining = review_family(self.store, self.pending, evidence=evidence,
                                  operations={"view", "schedule", "intake", "check_in"})
        cleared = self.pending.keys() - remaining.keys()
        approved = (g for g in self.session.my_accounts()
                    if g.kind == "patient" and g.practice == PRACTICE and g.subject in cleared)
        self.prep.record_approvals(approved, self.intake_answers)
        if "maya" in self.pending and "maya" not in remaining:
            self.invite = None
        self.pending = remaining
        self.intake_answers = {p: a for p, a in self.intake_answers.items() if p in remaining}
        self.page = "accounts"

    def _family_start(self, action, fields):
        if action == "latest":
            self.preview = self.booking_grants
            self.visible_bookings()
            self.moving = False
            self.page = "confirmed"
        elif action == "find":
            refs = selected(fields.get("person"), self.patients())
            self.preview = self.session.require_patients(PRACTICE, refs, "schedule",
                                                         selection=self.selection)
            blocks = self.clinic.search(self, refs, FAMILY, fields)
            self.search.prepare(self.session, self.selection, blocks)
            self.moving = False
            self.options = blocks
            self.page = "options"
        else:
            raise PermissionError

    def _family_booking(self, action, fields):
        if self.page == "options" and action == "change-search" and not self.moving:
            self.access("patient")
            self.search.cancel()
            self.options = ()
            self.page = "family"
        elif self.page == "confirmed" and action == "prepare":
            self.visible_bookings()
            self.prep.selected = ()
            self.page = "prepare"
        elif self.page == "confirmed" and action == "move":
            available = {a.patient: a for a in self.visible_bookings()
                         if a.day == DAY and self.prep.status(a) != "checked_in"}
            patients = selected(fields.get("person"), available)
            self.options = self.schedule.move_options(
                self.actor, [available[p].reference for p in patients], day=NEXT_DAY,
                provider=available[patients[0]].provider)
            self.moving = True
            self.page = "options" if self.options else "confirmed"
        elif self.page == "options" and action.startswith("book-"):
            self._confirm_family(int(action[5:]))
        else:
            raise PermissionError

    def _confirm_family(self, index):
        if not 0 <= index < len(self.options):
            raise ValueError
        block = self.options[index]
        self.check_preview(block.visits)
        if isinstance(block, groups.MoveBlock):
            try:
                with self.prep.coord.guard_move(block.originals):
                    result = self.schedule.confirm(self.actor, block, uuid4().hex)
            except (PermissionError, ValueError):
                self.options = ()
                self.page = "confirmed"
                raise
            moved = {a.reference: a for a in result}
            self.booked = tuple(moved.get(a.reference, a) for a in self.booked)
        else:
            reviewed = self.search.take(self.session, self.selection, index)
            try:
                self.booked = self.schedule.confirm(self.actor, reviewed, uuid4().hex)
                self.booking_grants = self.preview
                self.clinic.remember(self.booked, self.booking_grants)
            except ValueError:
                self.options = ()
                self.page = "family"
                raise
        self.moving = False
        self.page = "confirmed"

    def _compare_team(self, action, fields):
        self.access("staff")
        if action == "compare":
            self.scenario = choice(fields, "constraint", SCENARIOS)
        elif action == "back":
            self.page = "planner"
        else:
            raise PermissionError

    def _rounds(self, action, fields):
        if self.page == "roster" and action == "submit":
            site = self.access("facility", "roster").site
            refs = selected(fields.get("resident"), self.roster.residents(self.session, self.selection))
            self.schedule.add_to_rounds(self.actor, site, [self.need(p) for p in refs])
        elif self.page == "planner" and action == "recalculate":
            self.access("staff")
            margin = self.margin
            if "margin" in fields:
                self.access("staff", "manage_coverage")
                margin = int(choice(fields, "margin", MARGINS))
            previous_margin = self.margin
            self.start, self.end, self.minutes, self.margin = (
                choice(fields, "start", ("home", "office")),
                choice(fields, "end", ("home", "office")),
                int(choice(fields, "minutes", ("120", "150", "180", "210", "240"))),
                margin,
            )
            if previous_margin != self.margin:
                self.operations.pricing.version += 1
        else:
            raise PermissionError

    def _planning(self, action, fields):
        self.access("staff")
        if action == "back":
            self.page = "planner"
        elif self.page == "split" and action == "site":
            self.site = choice(fields, "facility", SITES)
            self.friday = False
        elif self.page == "split" and action == "friday":
            if choice(fields, "facility", SITES) != self.site:
                raise ValueError
            self.friday = not self.friday
        elif self.page == "timing" and action == "forecast":
            self.use_history = not self.use_history
            self.revision += 1
            self.page = "planner"
        else:
            raise PermissionError

    def allocation(self):
        self.access("staff")
        needs = self.requests(self.site)
        plan = split_requests(needs, self.friday, DAY, self.now, lambda: self.access("staff"),
                              lambda resident: self.roster.active_period(
                                  PRACTICE, "operator-" + self.site, self.site, resident))
        if self.requests(self.site) != needs:
            raise PermissionError("Refresh the roster after a change to resident requests.")
        return plan

    def can_review(self, actor, practice):
        if not self.session or actor != self.actor or practice != PRACTICE:
            return False
        return "review" in self.access("staff").operations

    def _week(self, action):
        self.access("staff")
        if action == "back":
            self.page = "planner"
        elif action == "week":
            self.proposal = self.board.propose(self.actor, DAY, trigger="weekly")
            self.page = "week"
        elif action in ("approve", "decline"):
            self.proposal = self.board.review(self.actor, self.proposal.id, action)
        elif action == "refresh":
            self.proposal = self.board.propose(self.actor, DAY)
        elif action == "change" and not self.new_booking and self.proposal.status == "pending":
            self.access("staff", "review")
            self.new_booking = True
            self.revision += 1
        else:
            raise PermissionError

    def _series(self, action, fields):
        self.access("facility", "roster")
        self.access("facility")
        if action == "back":
            self.page = "roster"
            return
        residents = self.roster.residents(self.session, self.selection)
        if self.page == "roster" and residents:
            self.resident, self.cadence = residents[0], next(iter(CADENCES))
            self.skipped = ()
            self.page = "series"
        elif action in ("preview", "review-series"):
            resident = choice(fields, "subject", residents)
            cadence = choice(fields, "cadence", CADENCES)
            skip = ()
            if (resident, cadence) == (self.resident, self.cadence) and fields.get("skip"):
                active = self.standing.active(self.access("facility"))
                patterns = self.standing.patterns if active else CADENCES
                dates = {day.isoformat(): day for day in patterns[cadence].dates()}
                skip = tuple(dates[key] for key in selected(fields["skip"], dates))
            self.resident, self.cadence, self.skipped = resident, cadence, skip
            if action == "review-series":
                self.standing.prepare()
        else:
            raise PermissionError

    def occurrences(self):
        grant = self.access("facility")
        if self.standing.active(grant):
            return self.standing.occurrences()
        period = self.roster.require_resident(self.session, self.selection, self.resident)
        pattern = CADENCES[self.cadence]
        # The practice provided these remaining minutes after other visits and travel.
        modes = {0: "fixed", 2: "flexible", 4: "on-demand"}
        segments = {day: groups.Segment(day, LEE, 30, modes[day.weekday()],
                                        confirmed=day != DAY + timedelta(days=4), start=540)
                    for day in pattern.dates()}

        def fits(need, end):
            midnight = datetime.combine(need.day, datetime.min.time(), tzinfo=timezone.utc)
            start = midnight + timedelta(minutes=segments[need.day].start)
            finish = start + timedelta(minutes=need.minutes or 1)
            return start >= self.now and (end is None or finish <= end)

        existing = self.requests(grant.site)
        if (grant.subject, grant.site) == ("operator-A", "A"):
            existing += self.wednesday.existing()
        return preview_recurring(
            self.need(self.resident), pattern, segments.values(),
            authorize=lambda need: fits(need, grant.expires_at),
            in_service=lambda need: fits(need, period.end), skip=self.skipped,
            existing=existing,
        )

    def unregistered(self):
        linked = set(self.patients(operation=None))
        return [ref for ref in FAMILY if ref not in linked and ref not in self.pending]
