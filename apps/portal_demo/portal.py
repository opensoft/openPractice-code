"""Server-rendered portal. Single-use forms retain all trusted choices on the host."""

from dataclasses import replace
from datetime import datetime, timezone
from html import escape
from secrets import token_urlsafe

from practice import CLINIC_HOURS, DAYS, FamilyFilter, NAMES, SITES, connected, duration, require, schedulable
from rounds import Planner, RosterForm
from weekly import planner_page
from series import WEEKLY, weekly_preview
from weekly_requests import PENDING, dated_totals


BILLING_STATUS = "Billing is unavailable in this demo. Balances and payments are disabled."
SCHEDULE_FAMILY = "Schedule family"
OFFER_BATCH = 10
VIEW_ONLY = "Simulate view-only approval"
ACCESS_REVIEW = "Review family access"
ACCESS_NOTE = ("Demo only. Act as the practice reviewer to end one person’s access through this login. "
               "Existing appointments stay scheduled. Restoring access requires a new practice review.")


def view_details(grants):
    for ref, grant in connected(grants).items():
        if "schedule" not in grant.operations:
            role = "Self" if grant.relationship == "self" else "Dependent"
            yield f"{NAMES[ref]} · {role} · View only until {grant.expires_at:%b %d, %Y %H:%M} UTC"


def checkbox(key, label, checked=False):
    mark = " checked" if checked else ""
    return (f'<label><input type="checkbox" name="ref" value="{escape(key)}"{mark}>'
            f'<span>{escape(label)}</span></label>')


def stamp(instant, day=False):
    return datetime.fromtimestamp(instant, timezone.utc).strftime("%a, %b %-d · %H:%M" if day else "%H:%M")


def title(section, heading, detail):
    return f'<small>{section}</small><h1>{heading}</h1><p>{detail}</p>'


def panel(content):
    return f'<section>{content}</section>'


class PortalUI:
    def __init__(self, practice):
        self.db = practice
        self.flutter_available = False
        self.who = self.session = None
        self.actions = {}
        self.offers = ()
        self.has_more = False
        self.focus = None
        self.visit_order = ()
        self.message = ""
        self.filters = FamilyFilter()
        self.screen = self.login_page
        self.site = "N1"
        self.roster_edits = None
        self.later_draft = None

    def form(self, label, callback, fields="", style=""):
        token = token_urlsafe(24)
        self.actions[token] = callback
        return (f'<form method="post" action="/" class="{style}">'
                f'<input type="hidden" name="action" value="{token}">{fields}'
                f'<button type="submit">{escape(label)}</button></form>')

    def choice_buttons(self, choices):
        buttons = []
        for label, action in choices:
            key = token_urlsafe(24)
            self.actions[key] = action
            buttons.append(f'<button type="submit" name="action" value="{key}">{escape(label)}</button>')
        return '<div class="buttons">' + "".join(buttons) + '</div>'

    def button(self, label, callback, style=""):
        return self.form(label, lambda refs: callback(), style=style)

    def act(self, token, refs):
        action = self.actions.get(token)
        require(action is not None)
        self.actions.clear()
        action(refs)

    def navigate(self, screen, message=""):
        self.later_draft = None
        self.roster_edits = None
        self.offers = ()
        self.focus = None
        self.visit_order = ()
        self.screen = screen
        self.filters = FamilyFilter()
        self.message = message

    def sign_in(self, who):
        self.session = self.db.login(who)
        self.who = who
        self.navigate(self.accounts)

    def sign_out(self):
        if self.session:
            self.session.logout()
        self.who = self.session = None
        self.navigate(self.login_page, "Signed out. Your synthetic records are saved.")

    def login_page(self):
        welcome = title(f"{escape(self.db.display_name)} · January 2027", "Welcome to your portal",
                        "Choose a fictional login. No password or personal information is needed.")
        returning = ('<h2>Maya</h2><p>Register a family, coordinate facility visits and plan rounds '
                     'with one login.</p>' + self.button("Sign in as Maya", lambda: self.sign_in("maya")))
        if self.db.registered("lea"):
            other = ('<h2>Lea</h2><p>Patient and family access only. This household has its own records.</p>'
                     + self.button("Sign in as Lea", lambda: self.sign_in("lea")))
        else:
            other = ('<h2>New here?</h2><p>Create a second household without a practice invitation. '
                     'Patient access starts after review.</p>'
                     + self.button("Register", lambda: self.navigate(self.verify), "light"))
        return welcome + '<div class="grid">' + panel(returning) + panel(other) + '</div>'

    def verify(self):
        def complete():
            self.db.verify()
            self.navigate(self.login_page, "Lea’s demo login is verified. Sign in to add patients.")

        return title("Register", "Create Lea’s login", "Email verification is simulated on this device.") + panel(
            self.button("Simulate email verification", complete)
            + self.button("Back to login", lambda: self.navigate(self.login_page), "text"))

    def accounts(self):
        grants = self.session.my_accounts()
        patients = schedulable(self.session)
        pending = self.db.pending(self.who)
        outstanding = len(pending)
        content = title(f"Welcome, {NAMES[self.who]}", "My Accounts", "Choose how you want to use the portal today.")
        family = f'<small>Family</small><h2>{len(connected(grants))} connected patients</h2>'
        family += "".join(f"<p>{escape(line)}</p>" for line in view_details(grants))
        if outstanding:
            family += f'<p>{outstanding} awaiting practice review</p>'
            for ref, receipt in pending.items():
                family += self.button("Withdraw registration for " + NAMES[ref],
                                      lambda r=receipt: self.withdraw(r), "light")
        for ref in patients:
            label = NAMES[ref] + (" · Self" if ref == self.who else " · Dependent")
            family += self.button(label, lambda r=ref: self.family(r), "link")
            family += self.button("Visits for " + NAMES[ref], lambda g=patients[ref]: self.open_visits(g), "light")
        if patients:
            family += self.button(SCHEDULE_FAMILY, lambda: self.family())
        if connected(grants):
            family += self.button(ACCESS_REVIEW, lambda: self.navigate(self.access_review), "light")
        if outstanding or self.db.available(self.who) or self.db.renewable(self.who):
            family += self.button("Review registrations" if outstanding else "Add Login",
                                  lambda: self.navigate(self.intake), "light" if patients else "")
        work = ""
        if any(g.kind == "staff" for g in grants):
            work += panel(f'<small>Staff · {escape(self.db.display_name)}</small><h2>Provider schedule</h2>'
                          '<p>Review prior visits and plan Monday and Wednesday rounds.</p>'
                          + self.button("Plan rounds", lambda: self.navigate(self.planner)))
        facilities = [g.site for g in grants if g.kind == "facility"]
        if facilities:
            work += panel('<small>Facilities</small><h2>Resident rosters</h2>' + "".join(
                self.button(SITES[s], lambda site=s: self.facility(site), "link") for s in facilities))
        work += panel(f"<h2>Billing</h2><p>{BILLING_STATUS}</p>")
        return (content + '<div class="grid"><div>' + panel(family) + self.visits()
                + '</div><div>' + work + '</div></div>')

    def access_rows(self):
        for ref, grant in connected(self.session.my_accounts()).items():
            role = "Self" if grant.relationship == "self" else "Dependent"
            rights = "View and schedule" if "schedule" in grant.operations else "View only"
            line = f"{NAMES[ref]} · {role} · {rights} until {grant.expires_at:%b %d, %Y %H:%M} UTC"
            yield line, "Simulate revocation for " + NAMES[ref], lambda g=grant: self.end_access(g)

    def access_review(self):
        body = title("My Accounts", ACCESS_REVIEW, ACCESS_NOTE)
        for line, label, command in self.access_rows():
            body += panel(f"<p>{escape(line)}</p>" + self.button(label, command, "light"))
        return body

    def end_access(self, grant):
        self.db.simulate_revocation(self.who, self.session, grant)
        self.navigate(self.accounts, "Access ended for this login. Appointments are unchanged.")

    def withdraw(self, receipt):
        self.session.withdraw_registration(receipt)
        self.navigate(self.accounts, "Registration withdrawn. You can submit a new registration.")

    def review_action(self, stage, entries):
        expected = {ref: row["receipt"] for ref, row in entries.items()
                    if row["id"] is None and (row["patient"] is None) == (stage == "match")}
        return lambda refs: self.review(stage, refs, expected)

    def review_choices(self, stage, label, entries):
        yield label, self.review_action(stage, entries)
        if stage == "approve":
            yield VIEW_ONLY, self.review_action("view", entries)

    def intake(self):
        content = title("Add Login · New patients", "Register family",
                        "Choose any family members. Each person gets a separate registration and access review.")
        entries = self.db.intake(self.who)
        for stage, caption, label in [
                ("match", "Submitted · awaiting registry match", "Simulate registry match"),
                ("approve", "Matched · awaiting representation review", "Simulate practice approval")]:
            pending = [ref for ref, row in entries.items() if row["id"] is None
                       and (row["patient"] is None) == (stage == "match")]
            if pending:
                fields = "".join(checkbox(r, NAMES[r], True) for r in pending)
                buttons = self.choice_buttons(self.review_choices(stage, label, entries))
                note = " Practice approval includes scheduling." if stage == "approve" else ""
                content += panel(f'<h2>{caption}</h2><p>Demo only · Act as a separate practice reviewer.{note}</p>'
                                 f'<form method="post" action="/">{fields}{buttons}</form>')
        available = self.db.available(self.who)
        if available:
            fields = "".join(checkbox(r, NAMES[r] + (" · Self" if r == self.who else " · Child"), True)
                             for r in available)
            content += panel('<h2>New patients</h2><p>Use the household’s fictional contact for everyone selected.</p>'
                             + self.form("Register selected", self.registration_action(), fields))
        renewals = list(self.renewal_actions())
        if renewals:
            content += panel("<h2>Previous registrations</h2>" + "".join(
                self.button(label, command, "light") for label, command in renewals))
        patients = schedulable(self.session)
        if patients:
            names = ", ".join(NAMES[r] for r in patients)
            content += panel(f'<h2>Scheduling available</h2><p>{names}</p>'
                             + self.button(SCHEDULE_FAMILY, lambda: self.family()))
        elif not available and not renewals and not self.db.pending(self.who):
            content += panel("<h2>Registration complete</h2><p>Review access for each person in My Accounts.</p>")
        return content

    def renewal_actions(self):
        revision = self.db.registration_revision(self.who)
        for ref, previous in self.db.renewable(self.who).items():
            def request(r=ref, old=previous):
                self.db.request_review(self.who, self.session, r, old, revision)
                self.message = "New review requested. Access stays off until the practice approves."

            yield "Request new review for " + NAMES[ref], request

    def registration_action(self):
        revision = self.db.registration_revision(self.who)
        return lambda refs: self.register(refs, expected=revision)

    def register(self, refs, *, expected=None):
        self.db.register(self.who, self.session, refs, expected=expected)
        self.message = "Registration received. Practice review is still required."

    def review(self, stage, refs, expected):
        self.db.simulate_review(self.who, stage, refs, expected=expected)
        self.message = {
            "match": "Registry records matched. Access still requires approval.",
            "approve": "Scheduling approved for the selected family members.",
            "view": "View only approved. See My Accounts for access details.",
        }[stage]

    def open_visits(self, grant):
        selection = self.session.switch(grant.id)
        self.navigate(lambda: self.patient_visits(selection, grant))

    @staticmethod
    def visit_line(row):
        if type(row["starts"]) is not int or type(row["ends"]) is not int:
            return "Visit time unavailable. Contact the practice."
        times = f"{stamp(row['starts'], True)}–{stamp(row['ends'])} UTC"
        return f"{times} · {row['clinician']} · {row['location']}"

    def visit_details(self, selection, grant):
        rows = self.db.upcoming(self.session, selection, grant)
        if not rows:
            return [("Upcoming visits", "No upcoming confirmed appointments.", [])]
        details = []
        groups = self.db.family_groups(self.who, self.session, selection, grant, rows)
        for i, row in enumerate(rows):
            actions = []
            if self.db.cancellable(row):
                move = f"Move visit · {stamp(row['starts'], True)}"
                actions.append((move, lambda r=row: self.navigate(lambda: self.move_review(selection, grant, r))))
                args = self.who, self.session, selection, grant, row
                members = groups.get(row["thread"])
                if members:
                    follow_up = self.follow_up_window(row)
                    if follow_up:
                        label = f"Find family follow-up · {stamp(row['starts'], True)}"
                        actions.append((label, lambda a=args, m=members, f=follow_up: self.follow_up(a, m, f)))
                    label = f"Move family together · {stamp(row['starts'], True)}"
                    actions.append((label, lambda a=args, m=members: self.navigate(lambda: self.family_review(a, m))))
                    label = f"Review family cancellation · {stamp(row['starts'], True)}"
                    actions.append((label, lambda a=args, m=members: self.navigate(
                        lambda: self.family_cancel_review(a, m))))
                label = f"Cancel visit · {stamp(row['starts'], True)}"
                actions.append((label, lambda r=row: self.navigate(lambda: self.cancel_review(selection, grant, r))))
            details.append(("Next visit" if i == 0 else "Later visit", self.visit_line(row), actions))
        return details

    @staticmethod
    def follow_up_window(row):
        later = [day for day in DAYS if day.timestamp() >= row["ends"]]
        if later and row["clinician"] in CLINIC_HOURS:
            return FamilyFilter(later[0], row["clinician"], through=later[-1] if len(later) > 1 else None)

    def follow_up(self, args, members, filters):
        _, _, selection, grant, anchor = args
        current = self.db.family_groups(*args[:-1], (anchor,))
        if current.get(anchor["thread"]) != members:
            self.navigate(lambda: self.patient_visits(selection, grant),
                          "Family visits changed. Review current appointments.")
            return
        order = tuple(g.subject for g, _ in members)
        self.family()
        self.find(order, filters=filters, order=order)
        if self.offers:
            self.message = "Review new appointments for the same family. Your existing visits stay booked."

    def family_review(self, args, members):
        _, _, selection, grant, _ = args
        current, choices = self.db.family_move(*args, expected=members)
        changed = "Family visits or available times changed. Review current appointments."
        if not current:
            self.navigate(lambda: self.patient_visits(selection, grant), changed)
            return self.screen()

        def confirm(slots, key):
            moved, _ = self.db.family_move(*args, expected=members, target=slots, key=key)
            message = f"Moved {len(moved)} family visits together." if moved else changed
            self.navigate(lambda: self.patient_visits(selection, grant), message)

        actions = [("Keep family visits", lambda: self.open_visits(grant))]
        for slots in choices:
            first = slots[0]
            label = (f"Move all {len(slots)} to {stamp(first['starts'], True)}–{stamp(slots[-1]['ends'])} UTC"
                     f" · {first['clinician']} · {first['location']}")
            actions.append((label, lambda s=slots, k=token_urlsafe(24): confirm(s, k)))
        detail = self.family_detail(members)
        note = "Keep this order at the new time." if choices else "No consecutive times available."
        return self.review_panel("Review family move", note, detail, actions)

    def family_detail(self, members):
        return " ".join(f"{NAMES[g.subject]} · {self.visit_line(row)}." for g, row in members)

    def family_cancel_review(self, args, members, selected=None):
        _, _, selection, grant, anchor = args
        current = self.db.family_groups(*args[:-1], (anchor,))
        changed = "Family visits changed. Review current appointments."
        if current.get(anchor["thread"]) != members:
            self.navigate(lambda: self.patient_visits(selection, grant), changed)
            return self.screen()
        key = token_urlsafe(24)

        if selected is None:
            selected = frozenset(g.subject for g, _ in members)

        def toggle(subject):
            updated = selected ^ {subject}
            self.navigate(lambda: self.family_cancel_review(args, members, updated))

        def confirm():
            done = self.db.cancel_family(*args, expected=members, key=key, selected=selected)
            count = "1 family visit" if len(selected) == 1 else f"{len(selected)} family visits"
            self.navigate(lambda: self.patient_visits(selection, grant), f"Cancelled {count}." if done else changed)

        actions = [("Keep family visits", lambda: self.open_visits(grant))]
        details = []
        for member, row in members:
            subject = member.subject
            cancel = subject in selected
            verb = "Cancel" if cancel else "Keep"
            details.append(f"{verb} {NAMES[subject]} · {self.visit_line(row)}.")
            label = f"Keep {NAMES[subject]}'s visit" if cancel else f"Include {NAMES[subject]} in cancellation"
            actions.append((label, lambda s=subject: toggle(s)))
        question = "Choose visits to cancel."
        if selected:
            count = "all" if len(selected) == len(members) else f"{len(selected)} of"
            question = f"Cancel {count} {len(members)} visits?"
            actions.append(("Confirm family cancellation", confirm))
        return self.review_panel("Review family cancellation", question, " ".join(details), actions)

    def move_review(self, selection, grant, row):
        args = self.who, self.session, selection, grant, row
        choices = self.db.move_options(*args)
        if choices is None:
            self.navigate(lambda: self.patient_visits(selection, grant),
                          "This visit changed. Review the current appointments.")
            return self.screen()

        def confirm(target, key):
            result = self.db.move_options(*args, target=target, key=key)
            message = ("Time or visit changed. Review the current appointments." if result is None else
                       "Visit moved. Other visits are unchanged.")
            self.navigate(lambda: self.patient_visits(selection, grant), message)

        actions = [("Keep visit", lambda: self.open_visits(grant))]
        for slot in choices:
            label = "Confirm move to " + self.visit_line(slot)
            actions.append((label, lambda s=slot, k=token_urlsafe(24): confirm(s, k)))
        note = "Your visit stays booked until you confirm." if choices else "No other times. Your visit stays booked."
        return self.review_panel("Review move", f"Move this visit for {NAMES[grant.subject]}?",
                                 self.visit_line(row) + ". " + note, actions)

    def cancel_review(self, selection, grant, row):
        current = self.db.upcoming(self.session, selection, grant)
        if row not in current or not self.db.cancellable(row):
            self.navigate(lambda: self.patient_visits(selection, grant),
                          "This visit changed. Review the current appointments.")
            return self.screen()
        key = token_urlsafe(24)

        def confirm():
            self.db.cancel_visit(self.who, self.session, selection, grant, row, key)
            self.navigate(lambda: self.patient_visits(selection, grant), "Visit cancelled. Other visits are unchanged.")

        actions = [("Keep visit", lambda: self.open_visits(grant)), ("Confirm cancellation", confirm)]
        return self.review_panel("Review cancellation", f"Cancel this visit for {NAMES[grant.subject]}?",
                                 self.visit_line(row), actions)

    def visit_panel(self, label, line, actions):
        buttons = "".join(self.button(name, command) for name, command in actions)
        return panel(f"<h2>{escape(label)}</h2><p>{escape(line)}</p>{buttons}")

    def review_panel(self, heading, label, line, actions):
        return title("My Accounts", heading, "") + self.visit_panel(label, line, actions)

    def patient_visits(self, selection, grant):
        details = self.visit_details(selection, grant)
        heading = title("My Accounts", "Visits for " + NAMES[grant.subject], "Confirmed appointments in UTC.")
        return heading + "".join(self.visit_panel(*detail) for detail in details)

    def visits(self):
        rows = self.db.appointments(self.session)
        if not rows:
            return ""
        return panel('<h2>Confirmed appointments</h2>' + "".join(
            f'<article><b>{NAMES[r["patient"]]} · {r["clinician"]}</b>'
            f'<div>{stamp(r["starts"], True)}–{stamp(r["ends"])} UTC · {r["location"]}</div></article>'
            for r in rows))

    def family(self, ref=None):
        self.navigate(self.calendar)
        self.focus = {ref} if ref else None

    def searches(self):
        for label, filters in self.filters.choices():
            yield label, lambda refs, f=filters: self.find(refs, filters=f)

        last = self.filters.through or self.filters.day
        if last and last < DAYS[-1]:
            yield "Find next available day", self.next_family_day
        if not self.offers:
            return
        choices = self.offers[0].choices
        if self.has_more:
            limit = len(self.offers) + OFFER_BATCH
            yield "Show more appointments", lambda refs: self.more(refs, choices, limit)
        for index, (before, after) in enumerate(zip(choices, choices[1:])):
            if duration(before.patient) == duration(after.patient):
                label = f"Move {NAMES[after.patient]} before {NAMES[before.patient]}"
                yield label, lambda refs, i=index: self.reorder(refs, choices, i)

    def next_family_day(self, refs):
        """Search strictly after the current date or range. Never split the selected family."""
        original = self.filters
        last = original.through or original.day
        require(last and last < DAYS[-1])
        for day in DAYS:
            if day > last:
                self.find(refs, filters=replace(original, day=day, through=None))
                if self.offers:
                    self.message = "Next available day for your selection. Review the times before confirming."
                    return
        self.filters = original
        self.message = "No later published day fits your selection. Try another time or provider."

    def _current_order(self, refs, choices):
        self.offers = ()
        patients = schedulable(self.session)
        require(all(c.patient in patients and patients[c.patient].id == c.grant for c in choices))
        order = [c.patient for c in choices]
        require(len(set(refs)) == len(refs) and set(refs) <= set(patients))
        if set(order) != set(refs):
            self.focus = set(refs)
            self.message = "Find appointments for the new selection first."
            self.visit_order = ()
            return
        return order

    def more(self, refs, choices, limit):
        if self._current_order(refs, choices):
            self.find(refs, limit=limit)

    def reorder(self, refs, choices, index):
        order = self._current_order(refs, choices)
        if order:
            order[index], order[index + 1] = order[index + 1], order[index]
            self.find(refs, order=tuple(order))

    def find(self, refs, *, filters=None, order=None, limit=OFFER_BATCH):
        filters = filters or self.filters
        self.offers = ()
        if order is None and self.visit_order and set(self.visit_order) == set(refs):
            order = self.visit_order
        # One extra result tells us when to offer another batch. Repeat the live search each time.
        self.active, results = self.db.search(self.who, self.session, refs, filters=filters, order=order,
                                              limit=min(limit + 1, 100))
        self.offers = results[:limit]
        self.has_more = len(results) > limit
        self.visit_order = order or ()
        self.focus = set(refs)
        self.filters = filters
        if not self.offers:
            self.message = "No consecutive visits fit. Try another day, time or provider."

    def confirm(self, offer, request_id):
        visits = self.db.booking.confirm(self.db.command, self.db.principal(self.who), self.session,
                                         self.active, request_id, offer.choices)
        self.navigate(self.accounts, f"Confirmed {len(visits)} individual appointments on one calendar.")

    def calendar_patients(self):
        patients = schedulable(self.session)
        if not patients:
            self.navigate(self.accounts, "Family access changed. No patients are available for scheduling.")
        elif self.offers:
            # Another browser may have ended a relationship after the search.
            for offer in self.offers:
                if any(c.patient not in patients or patients[c.patient].id != c.grant for c in offer.choices):
                    self.offers = ()
                    self.visit_order = ()
                    self.message = "Family access changed. Review the remaining patients before searching again."
                    break
        return patients

    def calendar(self):
        patients = self.calendar_patients()
        if not patients:
            return self.accounts()
        content = title("Family calendar", SCHEDULE_FAMILY,
                        "Find consecutive visits with one provider on the same day. Times are in UTC.")
        fields = "".join(checkbox(r, f"{NAMES[r]} · {duration(r)} min", self.focus is None or r in self.focus)
                         for r in patients)
        buttons = self.choice_buttons(self.searches())
        content += panel(f'<form method="post" action="/">{fields}<h2>{escape(self.filters.summary())}</h2>'
                         '<p>Choose a day, then use Through for a range. Morning ends at noon UTC.</p>'
                         f'{buttons}</form>')
        if self.offers:
            content += ('<h2>Available blocks</h2>'
                        '<p>Choose one block. Availability is checked again when you confirm.</p>')
            content += '<div class="grid">'
            for offer in self.offers:
                start = offer.starts
                itinerary = []
                for choice in offer.choices:
                    itinerary.append(f"{stamp(start)} {NAMES[choice.patient]}")
                    start += duration(choice.patient) * 60
                detail = (f'<h3>{stamp(offer.starts, True)}–{stamp(offer.ends)}</h3>'
                          f'<b>{offer.clinician} · {offer.location}</b><p>{" · ".join(itinerary)}</p>')
                content += panel(detail + self.button(
                    "Confirm appointments", lambda o=offer, key=token_urlsafe(24): self.confirm(o, key)))
            content += '</div>'
        return content + self.visits()

    def facility(self, site):
        self.navigate(self.roster)
        self.site = site

    def date_actions(self, form):
        groups = {}
        residents = {}
        for row in form.weekly:
            groups.setdefault(row.day, []).append(row)
            residents.setdefault(row.resident, []).append(row)
        for ref, dates in residents.items():
            yield f"Add a date for {ref}", lambda rows=tuple(dates): self.navigate(
                lambda: self.additional_date_review(form, rows))
            if len(dates) > 1:
                label = f"Review {len(dates)} dates for {ref}"
                yield label, lambda rows=tuple(dates): self.navigate(
                    lambda: self.withdraw_review(form, rows, by_resident=True))
                for targets in form.queue.resident_options(dates):
                    label = f"Move {len(dates)} dates for {ref} to {targets[0]:%A}s"
                    yield label, lambda rows=tuple(dates), days=targets: self.navigate(
                        lambda: self.resident_move_review(form, rows, days))
        for day, group in groups.items():
            if len(group) < 2:
                continue
            label = f"Review withdrawal · {len(group)} requests · {day:%b %d}"
            yield label, lambda rows=tuple(group): self.navigate(lambda: self.withdraw_review(form, rows))
            for target in group[0].destinations:
                if all(target in row.destinations for row in group):
                    label = f"Move {len(group)} requests · {day:%b %d} to {target:%b %d}"
                    yield label, lambda rows=tuple(group), d=target: self.move_date(form, rows, d)

    def additional_date_review(self, form, rows):
        ref = rows[0].resident
        minutes, dates = form.queue.additional_dates(form.session, form.selection, rows)
        if not dates:
            self.navigate(self.roster, "No additional dates available. Review the current roster.")
            return self.screen()

        def submit(day):
            form.queue.add_date(form.session, form.selection, rows, day, minutes)
            self.navigate(self.roster, f"Requested {day:%b %d} for {ref}. No time is reserved.")

        actions = [("Keep current requests", lambda: self.navigate(self.roster))]
        actions.extend((f"Request {day:%a %b %d} for {ref}", lambda d=day: submit(d)) for day in dates)
        label = f"{SITES[self.site]} · Resident {ref} · {minutes} additional patient minutes"
        existing = ", ".join(f"{row.day:%a %b %d}" for row in rows)
        detail = f"Keep {existing} and request one more date. Practice review is required. No time is reserved."
        return self.review_panel("Request another date", label, detail, actions)

    def resident_move_review(self, form, rows, targets):
        visible, _ = form.queue.weekly_state(form.session, form.selection)
        current = form.queue.request_group(visible, rows[0], by_resident=True)
        if current != rows or targets not in form.queue.resident_options(current):
            self.navigate(self.roster, "Requests changed. Review the current roster.")
            return self.screen()

        def confirm():
            form.queue.move_resident(form.session, form.selection, rows, targets)
            self.navigate(self.roster, f"Moved {len(rows)} requests for {rows[0].resident}. No time is reserved.")

        label = f"{SITES[self.site]} · Resident {rows[0].resident}"
        detail = " ".join(f"{r.day:%a %b %d} to {d:%a %b %d} ({r.minutes} min)." for r, d in zip(rows, targets))
        note = " Practice review is required. No time is reserved."
        actions = [("Keep dates", lambda: self.navigate(self.roster)), ("Confirm new dates", confirm)]
        return self.review_panel("Review new dates", label, detail + note, actions)

    def withdraw_review(self, form, rows, *, by_resident=False):
        current, _ = form.queue.weekly_state(form.session, form.selection)
        if rows != form.queue.request_group(current, rows[0], by_resident=by_resident):
            self.navigate(self.roster, "Requests changed. Review the current roster.")
            return self.screen()

        if by_resident:
            withdraw = form.queue.withdraw_resident
            subject = "Resident " + rows[0].resident
            detail = ", ".join(f"{r.day:%a %b %d} ({r.minutes} min)" for r in rows)
            message = f"Withdrew {len(rows)} requests for {subject}. Other residents are unchanged."
        else:
            withdraw = form.queue.withdraw_date
            subject = f"{rows[0].day:%a %b %d}"
            detail = ", ".join(f"{r.resident} ({r.minutes} min)" for r in rows)
            message = f"Withdrew {len(rows)} requests for {rows[0].day:%b %d}. Other dates are unchanged."

        def confirm():
            withdraw(form.session, form.selection, rows)
            self.navigate(self.roster, message)

        actions = [("Keep requests", lambda: self.navigate(self.roster)), ("Confirm withdrawal", confirm)]
        return self.review_panel("Review withdrawal", f"{SITES[self.site]} · {subject}",
                                 "Withdraw pending requests for " + detail + "?", actions)

    def move_date(self, form, rows, target):
        form.queue.move_date(form.session, form.selection, rows, target)
        self.message = (f"Moved {len(rows)} requests to {target:%b %d}. "
                        "Awaiting practice review. No time is reserved.")

    def move_actions(self, form, row):
        for target in row.destinations:
            yield row.move_label(target), lambda d=target: self.move_request(form, row, d)

    def move_request(self, form, row, target=None):
        day = form.queue.move_weekly(form.session, form.selection, row, target)
        self.message = (f"Request moved to {day:%b %d} for {row.resident}. "
                        "Awaiting practice review. No time is reserved.")

    def withdraw_request(self, form, row):
        form.queue.withdraw_weekly(form.session, form.selection, row)
        self.message = f"Request withdrawn for {row.resident} on {row.day:%b %d}. Other dates are unchanged."

    def roster(self):
        form = RosterForm(self.db, self.session, self.site)
        rows = form.rows
        minutes = sum(m for _, m, waiting in rows if waiting)
        content = title("Facility · Resident roster", SITES[self.site],
                        "Request visits without choosing a date or provider. The practice will review capacity.")
        queued = "".join(f'<article>Resident {r} · {m} min</article>' for r, m, waiting in rows if waiting)
        checked = form.checked(self)
        fields = "".join(checkbox(r, f"Resident {r} · {m} min", r in checked)
                         for r, m, _ in rows if r in form.available)
        if fields or form.review:
            buttons = self.choice_buttons(form.choices(self))
            content += panel(f'<h2>Available residents</h2><p>{escape(form.instructions())}</p>'
                             f'<form method="post" action="/">{fields}{buttons}</form>')
        if form.draft.residents or form.review:
            content += self.button("Clear draft", lambda: form.apply(self, (), save=True), "light")
        lines = weekly_preview(form)
        if lines:
            content += panel(f"<h2>{WEEKLY}</h2>" + "".join(f"<p>{escape(line)}</p>" for line in lines))
        if form.weekly:
            totals = "".join(f"<p>{escape(line)}</p>" for line in dated_totals(form.weekly))
            moves = "".join(self.button(label, move, "light") for label, move in self.date_actions(form))
            content += panel(f"<h2>{PENDING}</h2>{totals}{moves}" + "".join(
                f"<p>{escape(row.label())}</p>"
                + "".join(self.button(label, move, "light") for label, move in self.move_actions(form, row))
                + self.button(row.withdrawal_label(), lambda r=row: self.withdraw_request(form, r), "light")
                for row in form.weekly))
        return content + panel(f'<h2>Requested · {minutes} patient minutes</h2>{queued}'
                               '<p>Pending practice scheduling</p>')

    def planner(self):
        return planner_page(self, Planner(self.db, self.session))

    def render(self):
        self.actions.clear()
        body = self.screen()
        nav = '<a href="/flutter/">Flutter portal</a>' if self.flutter_available else ""
        if self.session:
            nav += self.button("My Accounts", lambda: self.navigate(self.accounts), "text")
            nav += self.button("Sign out", self.sign_out, "text")
        message = f'<div role="status">{escape(self.message)}</div>' if self.message else ""
        self.message = ""
        return ('<!doctype html><html lang="en"><head><meta charset="utf-8">'
                '<meta name="viewport" content="width=device-width,initial-scale=1">'
                f'<title>{escape(self.db.display_name)} · openPractice</title><link rel="stylesheet" href="/style.css">'
                '</head><body><header><nav><strong><i>+</i> openPractice</strong>' + nav + '</nav></header>'
                '<main><div class="banner">v0.3.0 · Isolated demo · Synthetic data only · Changes are saved</div>'
                + message + body + f'</main><footer>{escape(self.db.display_name)} · Fictional dates and identities · '
                'No external messages or live bookings</footer></body></html>')
