"""A single-use view contract for the local Flutter web client.

Return display text, synthetic checkboxes and opaque action handles. All identity,
scope, provider, slot, measurement and proposal decisions stay with the host.
"""

import json
from secrets import token_urlsafe

import friday
from dated_capacity import HEADING as CAPACITY_HEADING, capacity_lines
from staffing import HEADING, staffing_lines
from origins import alternatives
from portal import ACCESS_NOTE, ACCESS_REVIEW, BILLING_STATUS, PortalUI, SCHEDULE_FAMILY, stamp, view_details
from practice import NAMES, SITES, connected, duration, schedulable
from rounds import Planner, RETURN_MINUTES, TRIPS, date_of, RosterForm, signature
from series import WEEKLY, weekly_preview
from weekly_requests import PENDING, dated_totals


def section(heading, lines=(), actions=(), choices=()):
    return dict(heading=heading, lines=list(lines), actions=list(actions), choices=list(choices))


def option(ref, label, checked=True):
    return dict(ref=ref, label=label, checked=checked)


def itinerary(offer):
    start = offer.starts
    for choice in offer.choices:
        yield f"{stamp(start)} · {NAMES[choice.patient]}"
        start += duration(choice.patient)*60


def route_lines(before, plan):
    yield "Current · " + " to ".join(SITES[s] for s in before.order)
    for stop in plan.stops:
        yield f"{SITES[stop.site]} · {stop.patient_minutes} min · {', '.join(stop.scheduled)}"
    yield f"{plan.drive_minutes} min driving · {plan.overhead_minutes} setup · {plan.buffer_minutes} buffer"
    yield f"{plan.remaining_minutes} minutes free"
    if plan.pending:
        yield "Still waiting · " + ", ".join(plan.pending)


class FlutterPortal(PortalUI):
    def action(self, label, command):
        key = token_urlsafe(24)
        self.actions[key] = command
        return dict(label=label, key=key)

    def tap(self, label, callback):
        return self.action(label, lambda _: callback())

    def jump(self, label, screen):
        return self.tap(label, lambda: self.navigate(screen))

    def render(self):
        self.actions.clear()
        heading, sections = self.screen()
        nav = []
        if self.session:
            nav = [self.jump("My Accounts", self.accounts), self.tap("Sign out", self.sign_out)]
        doc = dict(version=1, heading=heading, sections=sections, navigation=nav, message=self.message)
        self.message = ""
        return json.dumps(doc)

    def login_page(self):
        sections = [section("Maya", ["Family, facility and practice access"],
                            [self.tap("Sign in as Maya", lambda: self.sign_in("maya"))])]
        if self.db.registered("lea"):
            sections.append(section("Lea", ["Family access only"],
                                    [self.tap("Sign in as Lea", lambda: self.sign_in("lea"))]))
        else:
            sections.append(section("New here?", ["Register a separate family without an invitation."],
                                    [self.jump("Register", self.verify)]))
        return f"Welcome to {self.db.display_name}", sections

    def verify(self):
        def verify_login():
            self.db.verify()
            self.navigate(self.login_page, "Lea’s fictional login is ready. Sign in to add patients.")
        return "Register", [section("Create Lea’s login", ["Email verification is simulated."],
                                    [self.tap("Simulate email verification", verify_login),
                                     self.jump("Back to login", self.login_page)])]

    def accounts(self):
        patients = schedulable(self.session)
        outstanding = self.db.pending(self.who)
        pending = len(outstanding)
        actions = [self.tap(NAMES[ref], lambda r=ref: self.family(r)) for ref in patients]
        actions.extend(self.tap("Visits for " + NAMES[ref], lambda g=grant: self.open_visits(g))
                       for ref, grant in patients.items())
        if patients:
            actions.append(self.tap(SCHEDULE_FAMILY, self.family))
        if pending or self.db.available(self.who) or self.db.renewable(self.who):
            actions.append(self.jump("Review registrations" if pending else "Add Login", self.intake))
        for ref, receipt in outstanding.items():
            actions.append(self.tap("Withdraw registration for " + NAMES[ref], lambda r=receipt: self.withdraw(r)))
        grants = self.session.my_accounts()
        if connected(grants):
            actions.append(self.jump(ACCESS_REVIEW, self.access_review))
        status = f"{len(connected(grants))} connected patients · {pending} awaiting review"
        sections = [section(f"{NAMES[self.who]}’s family", [status, *view_details(grants)], actions)]
        if any(g.kind == "staff" for g in grants):
            sections.append(section(f"Staff · {self.db.display_name}", ["Review visit history and plan rounds."],
                                    [self.jump("Plan rounds", self.planner)]))
        sites = [g.site for g in grants if g.kind == "facility"]
        if sites:
            sections.append(section("Facility rosters", actions=[
                self.tap(SITES[s], lambda site=s: self.facility(site)) for s in sites]))
        sections.append(section("Billing", [BILLING_STATUS]))
        return "My Accounts", sections + self.booked()

    def access_review(self):
        sections = [section("Practice review", [ACCESS_NOTE])]
        for line, label, command in self.access_rows():
            sections.append(section(line, actions=[self.tap(label, command)]))
        return ACCESS_REVIEW, sections

    def visit_panel(self, label, line, actions):
        return section(label, [line], [self.tap(name, command) for name, command in actions])

    def review_panel(self, heading, label, line, actions):
        return heading, [self.visit_panel(label, line, actions)]

    def patient_visits(self, selection, grant):
        details = self.visit_details(selection, grant)
        return "Visits for " + NAMES[grant.subject], [self.visit_panel(*detail) for detail in details]

    def booked(self):
        visits = self.db.appointments(self.session)
        if not visits:
            return []
        return [section("Confirmed appointments", [
            f"{NAMES[v['patient']]} · {v['clinician']} · {stamp(v['starts'], True)}–{stamp(v['ends'])} UTC"
            for v in visits])]

    def intake(self):
        entries = self.db.intake(self.who)
        sections = []
        for stage, heading, label in (
                ("match", "Awaiting registry match", "Simulate registry match"),
                ("approve", "Awaiting representation review", "Simulate practice approval")):
            refs = [r for r, row in entries.items() if row["id"] is None
                    and (row["patient"] is None) == (stage == "match")]
            if refs:
                actions = [self.action(name, command) for name, command in self.review_choices(stage, label, entries)]
                lines = ["Act as a separate fictional practice reviewer."]
                if stage == "approve":
                    lines.append("Practice approval includes scheduling.")
                sections.append(section(heading, lines, actions, [option(r, NAMES[r]) for r in refs]))
        available = self.db.available(self.who)
        if available:
            sections.append(section("New patients", ["Use the household’s fictional contact for this selection."],
                                    [self.action("Register selected", self.registration_action())],
                                    [option(r, NAMES[r] + (" · Self" if r == self.who else " · Child"))
                                     for r in available]))
        renewals = [self.tap(label, command) for label, command in self.renewal_actions()]
        if renewals:
            sections.append(section("Previous registrations", actions=renewals))
        if schedulable(self.session):
            sections.append(section("Approved patients", actions=[self.tap(SCHEDULE_FAMILY, self.family)]))
        if not sections:
            sections.append(section("Registration complete", ["Review access for each person in My Accounts."]))
        return "Register family", sections

    def calendar(self):
        patients = self.calendar_patients()
        if not patients:
            return self.accounts()
        choices = [option(r, f"{NAMES[r]} · {duration(r)} min", self.focus is None or r in self.focus)
                   for r in patients]
        actions = [self.action(label, command) for label, command in self.searches()]
        sections = [section("One day, one provider", [
            self.filters.summary(), "Choose a day, then use Through for a range. Morning ends at noon UTC.",
            "Availability is rechecked at confirmation."], actions, choices)]
        for offer in self.offers:
            label = f"{stamp(offer.starts, True)}–{stamp(offer.ends)}"
            submit = self.tap("Confirm appointments", lambda o=offer, k=token_urlsafe(24): self.confirm(o, k))
            sections.append(section(label, [f"{offer.clinician} · {offer.location}", *itinerary(offer)], [submit]))
        return SCHEDULE_FAMILY, sections + self.booked()

    def roster(self):
        form = RosterForm(self.db, self.session, self.site)
        rows = form.rows
        checked = form.checked(self)
        available = [option(r, f"Resident {r} · {m} min", r in checked)
                     for r, m, _ in rows if r in form.available]
        total = sum(m for _, m, waiting in rows if waiting)
        sections = []
        if available or form.review:
            actions = [self.action(label, command) for label, command in form.choices(self)]
            sections.append(section("Available residents", [form.instructions()], actions, available))
        if form.draft.residents or form.review:
            # Flutter disables selection actions when no boxes are checked.
            clear = self.tap("Clear draft", lambda: form.apply(self, (), save=True))
            sections.append(section("Shared draft", actions=[clear]))
        lines = weekly_preview(form)
        if lines:
            sections.append(section(WEEKLY, lines))
        if form.weekly:
            changes = [self.tap(label, move) for label, move in self.date_actions(form)]
            for row in form.weekly:
                changes.extend(self.tap(label, move) for label, move in self.move_actions(form, row))
                changes.append(self.tap(row.withdrawal_label(), lambda r=row: self.withdraw_request(form, r)))
            pending = dated_totals(form.weekly) + [row.label() for row in form.weekly]
            sections.append(section(PENDING, pending, changes))
        sections.append(section(f"Requested · {total} patient minutes",
                                [f"Resident {r} · {m} min" for r, m, waiting in rows if waiting]))
        return SITES[self.site], sections

    def planner(self):
        planner = Planner(self.db, self.session)
        data = planner.snapshot()
        key = signature(data)
        history = planner.history()
        current = next((r for r in history if (r["calendar"], r["timings"]) == key), None)
        total = sum(v.minutes for v in data.visits)
        lines = ["Dr. Choi · Jan 4, 2027 · 180 min Monday and 120 min Wednesday"]
        for site, name in SITES.items():
            visits = [v for v in data.visits if v.site == site]
            lines.append(f"{name} · {sum(v.minutes for v in visits)} min · " + ", ".join(v.id for v in visits))
        if history and not current:
            lines.append("Demand or estimates changed. Run Rebalance again.")
        sections = [section(f"{len(data.visits)} requests · {total} patient minutes", lines,
                            [self.tap("Rebalance week", lambda: planner.compare(key))])]
        requests = planner.weekly_requests()
        if requests:
            sections.append(section(PENDING, ["These dates await review outside the undated route plan.", *requests]))
            proposals = []
            preview = capacity_lines(planner, data, include_weeks=True, proposals=proposals)
            accept = [self.tap(p.label(), lambda option=p: option.confirm(planner)) for p in proposals]
            sections.append(section(CAPACITY_HEADING, preview, accept))
        options = list(friday.choices(planner))
        if options:
            sections.append(section(friday.HEADING, [friday.NOTE]))
            for label, commands in options:
                sections.append(section(label, actions=[self.tap(name, action) for name, action in commands]))
        if current:
            sections += self.proposal(planner, data, current["status"])
        sections += [self.history_card(planner, data, site) for site in SITES]
        sections.append(section(HEADING, staffing_lines(planner, data)))
        return "Plan rounds", sections

    def proposal(self, planner, data, status):
        result, key = data.compare(), signature(data)
        cards = [section(day, route_lines(before, after)) for day, before, after in
                 zip(("Monday", "Wednesday"), result.baseline, result.proposal)]
        choices = []
        if status == "pending":
            choices = [self.tap("Approve proposal", lambda: planner.compare(key, "approve")),
                       self.tap("Decline", lambda: planner.compare(key, "decline"))]
        cards.append(section(f"Weekly proposal · {status.title()}",
                             [f"{result.saved_minutes} minutes of driving saved",
                              "Review records a preference. Confirmed calendars stay unchanged."], choices))
        for heading, lines in alternatives(planner, data, result):
            cards.append(section(heading, ["Preview only. Approval keeps the office endpoints.", *lines]))
        return cards

    def history_card(self, planner, data, site):
        index = planner.recorded(site)
        visit = next(v for v in data.visits if v.site == site)
        name = SITES[site]
        lines = [f"{index} of 3 reviewed · {visit.minutes} min per resident",
                 f"{data.travel['office', site]} min drive in · {data.overhead[site]} min setup · "
                 f"{data.travel[site, 'office']} min drive back"]
        actions = []
        if index < len(TRIPS):
            drive, setup, minutes = TRIPS[index]
            lines.append(f"Prior round · {date_of(site, index)} · {minutes} min each · {drive} min drive in · "
                         f"{setup} min setup · {RETURN_MINUTES[index]} min drive back")
            actions.append(self.tap(f"Confirm {name} closeout",
                                    lambda: planner.closeout(site, index, include_return=True)))
        elif planner.recorded(site, returns=True) < 3:
            lines.append("Return drive still uses the default. Start a fresh demo to review three return trips.")
        return section(name + " · Prior rounds", lines, actions)
