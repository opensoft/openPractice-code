"""Server-rendered walkthrough. Display only fixed fixture labels and computed values."""
from billing_example import billing_settings, can_view_finance, finance
from components import button, check, dropdown, grid, line, metric, panel, select, title, toolbar
from day_example import SITE_DAY, STAFF_DAY
from day_views import progress
from estimate_example import duration_review
from family_example import visit_types
from lab import ACTOR, CADENCES, DATED, DAY, FAMILY, PRACTICE, SCENARIOS, SITES, dated_team, sim, team_example
from operations import STAFF_TOOLS, can_coordinate
from operations_views import provider, readiness, relationships, territories
from pricing_example import MARGINS, pricing
from published_example import OPERATOR, SITE
from published_views import CALENDAR, calendar, friday_coverage, publication, resident_name
from representatives import representatives
from standing_views import confirm_series, dates_panel, standing
from visit_prep import preparation

SIGN_IN = "Sign in"
MY_ACCOUNTS = "My Accounts"
BACK_TO_ROUTE = "Back to route"


def patient_name(ref):
    return FAMILY[ref][0] + " Lane"


def time(minute):
    hour, minutes = divmod(minute, 60)
    return f"{hour % 12 or 12}:{minutes:02} {'AM' if hour < 12 else 'PM'}"


# An illustration of the three synthetic stops. This never displays a private endpoint.
LANDSCAPE = """
<svg viewBox="0 0 360 255" aria-hidden="true" focusable="false">
 <circle cx="251" cy="83" r="48" fill="#ffcf78"/>
 <path d="M0 150 Q90 0 220 138 T395 118V260H0Z" fill="#90ccbb"/>
 <path d="M0 193 Q110 165 220 130 T380 133V260H0Z" fill="#4b9f8d"/>
 <path d="M0 168 Q210 128 370 230V260H0Z" fill="#247965"/>
 <path d="M87 255 C116 210 280 263 242 186 S51 150 96 109 S235 140 300 67"
       fill="none" stroke="#f8f3e4" stroke-width="17"/>
 <path d="M87 255 C116 210 280 263 242 186 S51 150 96 109 S235 140 300 67"
       fill="none" stroke="#438775" stroke-width="2" stroke-dasharray="6 6"/>
 <g fill="#125748"><path d="M30 135l15-48 16 48zM55 141l11-34 13 34zM288 181l18-68 19 68z"/>
 <rect x="43" y="131" width="4" height="16"/><rect x="304" y="173" width="5" height="23"/></g>
 <g id="house"><path fill="#fff8e7" d="M127 183v-42l33-31 33 31v42z"/>
 <path fill="#dc775b" d="M118 144l42-42 43 42h-12l-31-30-31 30z"/>
 <path fill="#155546" d="M152 183v-25h16v25zm-15-36h9v12h-9zm37 0h9v12h-9z"/></g>
 <g fill="#fffcf3" stroke="#103f37" stroke-width="4"><circle cx="98" cy="108" r="8"/>
 <circle cx="246" cy="193" r="8"/><circle cx="300" cy="67" r="8"/></g>
</svg>"""


def welcome(_):
    return f"""<section class="hero"><div>
        {title("Cedar Grove Family Care", "One login for every role.",
               "Schedule your family, request visits for residents or plan rounds for the practice.")}
        {button("Login", "login")}
        <p class="note">New here? Register through Login. This demo uses fictional accounts.</p>
        </div>{LANDSCAPE}</section>"""


def login(_):
    return (title("Cedar Grove Family Care", SIGN_IN, "Explore one of two sample accounts. "
                  "No passwords, personal information or real email required.")
            + '<div class="grid"><section><h2>Returning user</h2>'
            + '<p>Explore Maya’s existing facility and staff roles and add her family.</p>'
            + button(SIGN_IN, "signin") + '</section><section><h2>New here?</h2>'
            + '<p>Start fresh as a parent without invitations or workplace access.</p>'
            + button("Register", "signup", "secondary") + '</section></div>')


def verify(_):
    return (title("Registration", "Verify your email", "Maya Lane · maya@example.invalid")
            + '<section><p>This step simulates the verification link. No email will be sent.</p>'
            + button("Simulate email verification", "verify") + '</section>')


def verified(_):
    return (title("Registration", "Email verified", "Sign in to add your first patient. "
                  "Verification alone gives no access to patient records.")
            + button(SIGN_IN, "signin"))


def next_visit(lab):
    person, visit = lab.clinic.next_visit(lab)
    heading = title("Patients", "Next appointment", patient_name(person))
    if visit is None:
        return heading + panel("No upcoming appointments", "No confirmed visit is scheduled in this exercise.")
    return heading + panel("Confirmed", line("Date", f"{visit.day:%A, %B %d, %Y}")
                           + line("Time", f"{time(visit.start)} – {time(visit.end)} UTC")
                           + line("Provider", visit.provider) + line("Location", f"{PRACTICE} clinic"))


def _patient_rows(patients, clinic):
    rows = ""
    for person, grant in patients.items():
        detail = "Self" if person == "maya" else "Child"
        if "schedule" not in grant.operations:
            detail += " · Scheduling unavailable"
        rows += line(patient_name(person), detail)
        if clinic.can_view(grant):
            rows += button(f"Next visit for {FAMILY[person][0]}", f"next-{person}", "link")
    return rows


def accounts(lab):
    grants = [g for g in lab.session.my_accounts() if g.practice == PRACTICE]
    patients = {g.subject: g for g in grants if g.kind == "patient"}
    family = _patient_rows(patients, lab.clinic)
    if not patients:
        family = "<p>No patient profiles yet. Register yourself, your children or both.</p>"
    if lab.pending:
        family += button("Review pending registrations", "pending", "link")
    if lab.unregistered():
        family += button("Add Login", "add")
    if any("schedule" in grant.operations for grant in patients.values()):
        family += button("Schedule family", "family")
    facilities = "".join(button(SITES[g.site], "site-" + g.site, "tile")
                         for g in grants if g.kind == "facility" and {"schedule", "roster"} <= g.operations)
    if any(can_coordinate(g) for g in grants):
        facilities += button("Oak Terrace · Visit readiness", "readiness", "tile")
    if any(can_view_finance(g) for g in grants):
        facilities += button("Oak Terrace · Finance", "finance", "tile")
    cards = [f"<h2>Patients</h2>{family}"]
    if facilities:
        cards.append("<h2>Facilities</h2>" + facilities)
    staff = next((g for g in grants if g.kind == "staff"), None)
    if staff:
        tools = button("Plan rounds", "planner", "secondary") if "schedule" in staff.operations else ""
        tools += "".join(button(label, page, "tile") for page, (permission, label) in STAFF_TOOLS.items()
                         if permission in staff.operations)
        if tools:
            cards.append("<h2>Staff</h2>" + tools)
    entries = "".join(f"<section><i>{i:02}</i>{card}</section>" for i, card in enumerate(cards, 1))
    return (title("Welcome, Maya", MY_ACCOUNTS, "Choose who you are acting for at Cedar Grove.")
            + f'<div class="cards">{entries}</div>')


def add(lab):
    people = "".join(check("person", p, patient_name(p),
                           "Self" if p == "maya" else "Child", True)
                     for p in lab.unregistered())
    contacts = {"none": "No separate contact", **{p: patient_name(p) for p in lab.unregistered()}}
    details = (check("reuse", "confirmed", "Reuse household details", "Shared contact and guarantor")
               + dropdown("contact", "Separate contact for a selected person", contacts)
               + '<p class="note">These sample answers grant no access or billing authority.</p>')
    registration = panel("Register your family", people + details + button("Register selected", "register"))
    alternate = ""
    if "maya" in lab.unregistered():
        actions = ("<p>Ask the practice to match your own details privately. "
                   "Family selections apply only to new registrations.</p>"
                   + button("Link existing patient", "link", "secondary"))
        if lab.actor == ACTOR and lab.invite:
            actions += ("<p>Or use Maya’s sample invitation with a simulated identity check.</p>"
                        + button("Accept invitation", "invite", "secondary"))
        alternate = panel("Already a patient?", actions)
    return (title(MY_ACCOUNTS, "Add Login",
                  "The practice verifies each relationship separately.")
            + grid(registration + alternate))


def review(lab):
    entries = ""
    for ref in lab.pending:
        answers = lab.intake_answers.get(ref)
        details = ["Pending"]
        if answers and answers.contact:
            details.append("Separate contact" if answers.contact == "separate" else "Household contact")
        if answers and answers.guarantor:
            details.append("Shared guarantor")
        entries += line(FAMILY[ref][0], " · ".join(details))
    actions = button("Simulate practice approval", "review")
    if len(lab.pending) > 1:
        choices = {ref: patient_name(ref) for ref in lab.pending}
        actions += ('<h3>One relationship needs more review</h3>'
                    + dropdown("hold", "Keep pending", choices)
                    + button("Simulate partial approval", "partial", "secondary"))
    return (title("Patient access", "Awaiting review",
                  "A trusted reviewer must check each identity and the parent’s authority. "
                  "This simulation uses preverified examples.")
            + f'<section>{entries}{actions}</section>')


def family(lab):
    latest = button("View latest booking", "latest", "secondary") if lab.latest_visits() else ""
    lab.access("patient")
    patients = {p: patient_name(p) for p in lab.patients()}
    people = ""
    saved = {v.patient: v.visit_type for v in lab.clinic.saved.visits}
    for ref, name in patients.items():
        short, minutes = FAMILY[ref]
        people += check("person", ref, name, "", not saved or ref in saved)
        people += dropdown("visit-" + ref, f"Visit for {short}", visit_types(minutes), saved.get(ref))
    return (title("Patients", "Schedule family",
                  "Choose who needs a visit at the clinic. Everyone you select will see the same provider back to back.")
            + grid(panel("Who needs care?", people) + panel("When and with whom?", lab.clinic.preferences(patients)))
            + button("Find appointments", "find") + latest)


def _times(blocks):
    by_session = {}
    for index, block in enumerate(blocks):
        by_session.setdefault((block.day, block.provider), []).append((index, block))
    sections = ""
    for (day, provider), entries in by_session.items():
        heading = f"{provider} · {day:%A, %B %d}"
        choices = ""
        for index, block in entries:
            label = f"{time(block.start)} – {time(block.end)}"
            if len(by_session) > 1:
                label += f" · {provider} · {day:%b %d}"
            choices += button(label, f"book-{index}", "secondary")
        sections += panel(heading, f'<div class="slots">{choices}</div>')
    return sections


def options(lab):
    blocks = lab.options if lab.moving else lab.search.options(lab.session, lab.selection)
    revise = "" if lab.moving else button("Change search", "change-search", "secondary")
    if not blocks:
        return title("Patients", "No complete block",
                     "No appointments were booked. Try a different time, provider or group.") + revise
    first = blocks[0]
    lab.check_preview(first.visits)
    order = "".join(line(f"{i}. {patient_name(v.patient)}", f"{v.visit_type.capitalize()} · {v.minutes} min")
                    for i, v in enumerate(first.visits, 1))
    instruction = ("Choose a new time for the selected visits. The others will stay in place."
                   if lab.moving else "Select a time to confirm this entire group on the sample calendar.")
    return (title("Family appointments", f"{first.end-first.start} min together", instruction)
            + panel("Visit order", order + revise) + _times(blocks))


def confirmed(lab):
    bookings = lab.visible_bookings()
    rows = ""
    if lab.moving and not lab.options:
        rows = ('<p role="alert">No replacement block fits. Your existing appointments are unchanged. '
                'Select fewer people to search again.</p>')
    movable = False
    for visit in sorted(bookings, key=lambda a: (a.day, a.start)):
        slot = f"{visit.day:%a %b %d} · {time(visit.start)} – {time(visit.end)}"
        name = patient_name(visit.patient)
        if visit.day == DAY and lab.prep.status(visit) != "checked_in":
            rows += check("person", visit.patient, name, slot)
            movable = True
        else:
            rows += line(name, slot)
    if movable:
        rows += ('<p class="note">Select the visits you want to move to next Monday. '
                 'The current times stay reserved until you confirm a replacement.</p>'
                 + button("Move selected visits", "move"))
    # Loading readiness for later visits may outlive an earlier member's grant.
    lab.check_preview(bookings)
    count = len(bookings)
    return (title("Family appointments", f"{count} appointment{'s' if count != 1 else ''} confirmed",
                  "These visits are on the sample calendar only.")
            + panel(bookings[0].provider, rows)
            + button("Prepare for visits", "prepare"))


def _resident_row(default, needs, booked):
    name = resident_name(default.patient)
    row = line(name, f"Booked · {booked.start:%a %b %d, %H:%M}") if booked else ""
    for index, need in enumerate(needs, 1):
        duration = f"{need.minutes} min" if need.minutes else "Estimate pending"
        status = f"Pending · {need.day:%a %b %d}" if need.day else f"Request {index}"
        row += line(name, f"{status} · {duration}")
    if booked or any((n.reference, n.day) == (default.reference, default.day) for n in needs):
        return row, False
    duration = f"{default.minutes} min" if default.minutes else "Estimate pending"
    return row + check("resident", default.patient, name, duration), True


def _roster_bookings(lab, published, site):
    booked, upcoming = {}, {}
    if not published:
        requests = lab.requests(site)
        return booked, upcoming, requests, lab.roster.residents(lab.session, lab.selection)
    outcomes = lab.round_day.outcomes()
    entries, current = lab.wednesday.roster_data()
    residents = lab.roster.residents(lab.session, lab.selection)
    for row in entries:
        if not row.within(lab.roster.active_period(row.practice, OPERATOR, site, row.resident)):
            continue
        if row.start.date() < lab.standing.start:
            booked.setdefault(row.resident, row)
        elif row.start >= lab.now and row not in (outcomes or {}):
            upcoming.setdefault(row.resident, row)
    if outcomes is None:
        # Only a first appointment on Monday has an unknown disposition.
        upcoming = {person: row for person, row in upcoming.items() if row.start.date() != lab.standing.start}
    requests = [need for need, stay in current if lab.roster.is_current(stay)]
    return booked, upcoming, requests, residents


def roster(lab):
    grant = lab.access("facility", "roster")
    site = grant.site
    published = (site, grant.subject) == (SITE, OPERATOR)
    selection = lab.selection
    booked, upcoming, requests, residents = _roster_bookings(lab, published, site)
    if selection != lab.selection or lab.access("facility") != grant:
        raise PermissionError
    total = sum(r.minutes or 0 for r in requests)
    unknown = sum(r.minutes is None for r in requests)
    people = ""
    submit = ""
    for p in residents:
        row, available = _resident_row(lab.need(p), [r for r in requests if r.patient == p], booked.get(p))
        people += row
        if p in upcoming:
            people += line(resident_name(p), f"Next in series · {upcoming[p].start:%a %b %d, %H:%M}")
        if available:
            submit = button("Add to rounds", "submit")
    if people:
        submit += button("Recurring rounds", "series", "secondary")
    if published:
        submit += button(CALENDAR, "calendar", "secondary")
    if can_coordinate(lab.access("facility", "roster")):
        submit += button("Visit readiness", "readiness", "secondary")
    return (title("Facility roster", SITES[site], "Request a visit without choosing a clinician or date. "
                  "Requests remain pending until the practice confirms capacity.")
            + f'<section><h2>{len(requests)} {"request" if len(requests) == 1 else "requests"}</h2>'
            + f'<p>{total} estimated minutes · {unknown} awaiting an estimate</p>{people}{submit}</section>')


def series(lab):
    grant = lab.access("facility", "roster")
    site = grant.site
    selection = lab.selection
    period = lab.roster.require_resident(lab.session, selection, lab.resident)
    rows = lab.occurrences()
    residents = lab.roster.residents(lab.session, selection)
    if (selection != lab.selection or not lab.roster.is_current(period)
            or lab.access("facility") != grant or lab.resident not in residents):
        raise PermissionError
    controls = (select("subject", "Resident", residents, lab.resident)
                + select("cadence", "Visit pattern", CADENCES, lab.cadence))
    published = lab.standing.active(grant)
    intro = ("Choose visits starting January 11. Review the dates and times before booking."
             if published else "Preview a separate series for one resident. Monday is fixed, Wednesday is "
             "flexible and Friday needs confirmation. No visits are booked.")
    return (title(SITES[site], "Recurring rounds", intro)
            + dates_panel(rows, published, controls)
            + button("Back to roster", "back", "secondary"))


def _drive_times(legs):
    names = {**SITES, "home": "Home", "office": "Office"}
    rows = "".join(line(f"{names[start]} → {names[end]}", f"{minutes} min")
                   for start, end, minutes in legs)
    return "<h3>Drive times</h3>" + rows


def planner(lab):
    result, legs = lab.route_preview()
    plan = result.best
    management = "manage_coverage" in lab.access("staff").operations
    controls = (select("start", "Start from", ("home", "office"), lab.start)
                + select("end", "Return to", ("office", "home"), lab.end)
                + select("minutes", "Time window", (120, 150, 180, 210, 240), lab.minutes, " min"))
    if management:
        controls += dropdown("margin", "Target margin", MARGINS, str(lab.margin))
    lead = (title("Practice staff · Dr. Choi", "Plan rounds", "Three required sites. "
                  "Try different endpoints and time windows. Changes are previews only.")
            + toolbar(controls + button("Recalculate", "recalculate")))
    if lab.use_history:
        lead += '<p>Using reviewed times for this route and the next Rebalance.</p>'
    if plan is None:
        return lead + '<section>No feasible itinerary. Try a longer time window.</section>' + exercises(lab)
    old = result.baseline
    comparison = (f"Previous order · {old.drive_minutes} min driving · {len(old.scheduled)} visits"
                  if old else "Previous order exceeds the window.")
    stops = ""
    for index, stop in enumerate(plan.stops, 1):
        total = len(lab.route_requests(stop.site))
        stops += line(f"{index} · {SITES[stop.site]}",
                      f"{len(stop.scheduled)} of {total} · {stop.patient_minutes} min")
    pending = "".join(line(f"Resident {p}", result.reasons[p]) for p in plan.pending)
    timing = (f"{plan.patient_minutes} min with residents · {plan.overhead_minutes} min on site setup · "
              f"{plan.buffer_minutes} min buffer · {plan.remaining_minutes} min free")
    review = (button("Rebalance week", "week", "secondary")
              if "review" in lab.access("staff").operations else "")
    itinerary = f"""
        <section><h2>Suggested order</h2><div class="stats">
        {metric("Visits that fit", len(plan.scheduled))}{metric("Driving", str(plan.drive_minutes)+" min")}
        </div>{stops}<p>{timing}</p>{_drive_times(legs)}
        <p class="note">{comparison}</p><h3>{len(plan.pending)} pending</h3>
        {pending}{review}</section>"""
    if management:
        itinerary = grid(itinerary + coverage(lab, plan))
    return lead + itinerary + exercises(lab)


def exercises(lab):
    panels = panel("Split a roster across the week",
                   "<p>See who fits on Monday and Wednesday, then try Friday coverage.</p>"
                   + button("Split weekly requests", "split", "secondary"))
    panels += panel("Learn from recent rounds",
                    "<p>Compare the practice’s current estimates with reviewed observations.</p>"
                    + button("Compare estimates", "timing", "secondary"))
    panels += panel("Two clinicians, one facility",
                   "<p>Try nine visits with a provider limit, a callout or one shared assistant.</p>"
                   + button("Compare clinicians", "team", "secondary"))
    if "conduct_rounds" in lab.access("staff").operations:
        panels += panel("Rounds at Willow Court",
                        "<p>Reserve travel time and offer the remaining minutes to the facility.</p>"
                        + button("Wednesday round", "publication", "secondary")
                        + button("Standing rounds", "standing", "secondary"))
    if "review" in lab.access("staff").operations:
        if lab.transferred:
            message = "Resident A4 has moved to Oak Terrace."
            count = len(lab.held)
            if count:
                message += f'<h3>{count} request{"s" if count != 1 else ""} held for review</h3>'
            action = ""
        elif lab.transfer_is_busy():
            message = "Finish the current visit in Monday progress before simulating this transfer."
            action = ""
        else:
            message = ("Move Resident A4 from Willow Court to Oak Terrace. "
                       "Existing requests stay with the practice for review.")
            action = button("Simulate transfer", "transfer", "secondary")
        panels += panel("Practice review", f"<div>{message}</div>{action}")
    return grid(panels)


def shift_card(row):
    shift = row.shift
    window = shift.window
    heading = f"{window.day:%A} · {window.mode.capitalize()}"
    timing = (f"{window.minutes} min reserved · {shift.committed} min already assigned"
              f" · {shift.inbound + shift.outbound} min driving"
              f" · {shift.setup} min setup · {shift.buffer} min buffer")
    if window.mode == "on-demand" and not window.confirmed:
        return panel(heading, f"<p>{timing}</p><b>Awaiting coverage · 0 min available</b>")
    visits = ""
    for need, start in zip(row.assigned, row.starts):
        visits += line(f"Resident {need.patient}", f"{time(start)} – {time(start + need.minutes)}")
    return panel(heading, f"<p>{timing}</p><b>{row.used} of {shift.usable} min allocated</b>{visits}")


def split(lab):
    result = lab.allocation()
    visits = sum(len(row.assigned) for row in result.rows)
    pending = "".join(line(f"Resident {p.need.patient}", p.reason) for p in result.pending)
    controls = (dropdown("facility", "Facility", SITES, lab.site)
                + button("Load roster", "site", "secondary"))
    action = "Remove Friday coverage" if lab.friday else "Simulate Friday coverage"
    return (title("Practice staff · Dr. Lee", f"{visits} fit · {len(result.pending)} pending",
                  "Preview one facility at a time using current request durations. "
                  "Each day starts at 9 AM. Changing sites resets the Friday example.")
            + toolbar(controls)
            + grid("".join(shift_card(row) for row in result.rows)
                   + panel(SITES[lab.site], (pending or "<p>All requests fit.</p>")
                           + button(action, "friday")
                           + '<p class="note">No shift is extended or booked.</p>'))
            + button(BACK_TO_ROUTE, "back", "secondary"))


def route_summary(lab, learned):
    plan = lab.routes(learned=learned).best
    if not plan:
        return "No feasible route"
    return f"{len(plan.scheduled)} visits · {plan.drive_minutes} min on the road · {plan.remaining_minutes} min free"


def timing(lab):
    lab.access("staff")
    labels = {"drive": "Morning drive to Willow Court", "setup": "Willow Court setup",
              "contact": "Resident A1 checkup", "east_west": "Rebalance · East 1 to West 1"}
    estimates = ""
    for key, label in labels.items():
        forecast = lab.estimates[key]
        details = f"{forecast.samples} samples · {len(forecast.excluded)} excluded"
        estimates += line(label, f"{forecast.default} → {forecast.minutes} min") + f"<p>{details}</p>"
    compare = (line("Practice estimates", route_summary(lab, False))
               + line("Reviewed times", route_summary(lab, True)))
    change = "Restore practice estimates" if lab.use_history else "Use reviewed times"
    return (title("Practice staff · Monday mornings", "Compare estimates",
                  "Three prior Mondays inform each estimate. One interrupted checkup is excluded. "
                  "Charting time is separate.")
            + grid(panel("Current and learned minutes", estimates)
                   + panel("Effect on this route", compare
                           + "<p>Switch estimates for this route and the next Rebalance. "
                           "Existing requests and bookings stay unchanged.</p>"
                           + button(change, "forecast")))
            + button(BACK_TO_ROUTE, "back", "secondary"))


def _changed_visits(comparison):
    proposed = {a.id: a for a in comparison.preview.assignments}
    rows = ""
    for visit in comparison.prior.assignments:
        if visit.id not in comparison.affected:
            continue
        updated = proposed.get(visit.id)
        outcome = f"{updated.provider} at {time(updated.start)}" if updated else "Pending"
        others = [p for p in comparison.alternatives.get(visit.id, ())
                  if not updated or p != updated.provider]
        if others:
            outcome += f" · Eligible individually: {', '.join(others)}"
        rows += line(visit.id, f"{visit.provider} at {time(visit.start)} → {outcome}")
    return f"<details><summary>Review affected appointments</summary>{rows}</details>"


def team(lab):
    lab.access("staff")
    comparison = dated_team(lab.scenario) if lab.scenario in DATED else None
    result = comparison.preview if comparison else team_example(lab.scenario)
    scenarios = dropdown("constraint", "Coverage scenario", SCENARIOS, lab.scenario)
    overview = (f"{result.rostered} on roster · {result.eligible} eligible · {result.available} available"
                f" · {result.headcount} assigned")
    changes = ""
    if comparison:
        reason = {
            "expiry": "No replacement is approved for the affected visits.",
            "backup": "Dr. Kim is an approved substitute for Dr. Choi’s visits.",
            "scanner": "The team can share one scanner between 9:30 AM and 11:30 AM.",
            "leave": "Dr. Kim is approved to substitute but is on leave.",
        }[lab.scenario]
        changes = (f"<h3>Willow Court · January 11 · {len(comparison.affected)} visits affected</h3>"
                   f"<p>Dr. Choi’s credential expires before this round. {reason} "
                   "The January 4 assignments remain unchanged.</p>" + _changed_visits(comparison))
    cards = ""
    for provider, capacity in result.capacity.items():
        visits = sorted((a for a in result.assignments if a.provider == provider), key=lambda a: a.start)
        rows = "".join(line(a.id, f"{time(a.start)} – {time(a.end)}") for a in visits)
        cards += panel(provider, f"<p>{capacity} usable minutes</p>{rows}")
    pending = "".join(line(ref, reason) for ref, reason in result.pending.items())
    return (title("Practice staff · Separate example", f"{len(result.assignments)} of 9 visits fit", overview)
            + '<p>Each clinician reserves 60 minutes for travel and setup. Six visits take 15 minutes '
            'each and three take 30 minutes each. This comparison leaves the calendar unchanged.</p>'
            + toolbar(scenarios + button("Compare capacity", "compare"))
            + changes + grid(cards) + f'<h3>{len(result.pending)} pending</h3>{pending}'
            + button(BACK_TO_ROUTE, "back", "secondary"))


def coverage(lab, plan):
    lab.access("staff", "manage_coverage")
    economics = sim.profitability(len(plan.scheduled), 110, lab.minutes, 120, 15, 30)
    quote = sim.coverage_quote(economics, lab.margin, 52)
    return f"""
        <section><h2>Coverage at zero visits</h2>
        <p>52 rounds per year · {lab.margin}% target margin. For dated alternatives, open Coverage pricing in My Accounts.</p>
        {metric("Per round", f"${quote.per_round:,.2f}")}
        {metric("Monthly retainer", f"${quote.monthly:,.2f}")}
        {line("Reserved cost", f"${economics.cost:,.2f}")}
        <p class="note">$120 per provider hour, plus $15 direct cost and $30 overhead. Fees exclude clinical receipts.</p>
        <h3>Visits alone</h3>{line("Projected profit", f"${economics.profit:,.2f}")}
        <p class="note">Assumes $110 net per completed visit, without a coverage fee.</p></section>"""


def review_actions(lab):
    p = lab.proposal
    if p.status == "stale":
        return ('<p role="alert">The booking changed. Approval was blocked.</p>'
                + button("Refresh proposal", "refresh"))
    if p.status != "pending":
        return f"<p>Proposal {p.status}. The calendar is unchanged.</p>"
    actions = button("Approve proposal", "approve") + button("Decline proposal", "decline", "secondary")
    if not lab.new_booking:
        actions += button("Simulate new booking", "change", "secondary")
    elif lab.revision != p.revision:
        actions = '<p role="alert">A new visit at West 2 changed Wednesday’s schedule.</p>' + actions
    return actions


def week(lab):
    lab.access("staff")
    lab.access("staff", "review")
    result = lab.proposal.result
    rows = ""
    for label, plans in (("Current week", result.baseline), ("Proposed week", result.proposal)):
        rows += f'<section><h2>{label}</h2>'
        for day, plan in zip(("Monday", "Wednesday"), plans):
            names = " → ".join(s.replace("E", "East ").replace("W", "West ") for s in plan.order)
            rows += line(day, names) + f'<p>{plan.drive_minutes} min driving</p>'
        rows += metric("Total driving", str(sum(p.drive_minutes for p in plans)) + " min") + "</section>"
    gap = sim.territory_gap(32 * 60, 24 * 60)
    history = "".join(line(f"Revision {p.revision} · {p.trigger}", p.status.capitalize())
                      for p in lab.board.history(lab.actor))
    locks = "East 1 stays on Monday."
    if lab.use_history:
        locks += " The drive from East 1 to West 1 uses reviewed times."
    if lab.new_booking and lab.proposal.revision == lab.revision:
        locks += " West 2 has another 15-minute visit and stays on Wednesday."
    return (title("Rebalance · Separate weekly example", f"{result.saved_minutes} min saved",
                  f"Four facilities across two days. {locks} Both options cover every visit.")
            + grid(rows) + panel("Review history", history
                + "<p>Decisions stay in this exercise. No schedule will be published.</p>"
                + review_actions(lab))
            + '<p>North territory example · 32 hours needed and 24 available. '
            + f'Explore {gap // 60} more hours of qualified coverage.</p>' + button(BACK_TO_ROUTE, "back"))


def document(lab, token, error=False):
    navigation = ""
    if lab.session:
        if lab.page != "accounts":
            navigation += button(MY_ACCOUNTS, "accounts", "link")
        navigation += button("Sign out", "logout", "link")
    render = {"welcome": welcome, "login": login, "verify": verify, "verified": verified,
              "accounts": accounts, "add": add, "family": family,
              "review": review, "options": options, "confirmed": confirmed, "roster": roster,
              "next-visit": next_visit,
              "planner": planner, "week": week, "team": team, "series": series,
              "split": split, "timing": timing, "provider": provider, "readiness": readiness,
              "relationships": relationships, "territories": territories,
              "billing": billing_settings, "finance": finance, "pricing": pricing,
              "estimates": duration_review, "representatives": representatives,
              "standing": standing, "confirm-series": confirm_series,
              STAFF_DAY: lambda current: progress(current, time),
              SITE_DAY: lambda current: progress(current, time),
              "friday": friday_coverage, "calendar": lambda current: calendar(current, time),
              "publication": lambda current: publication(current, time),
              "prepare": lambda current: preparation(current, patient_name, time)}[lab.page]
    notice = '<p role="alert">Choose a valid selection and try again.</p>' if error else ""
    return f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
        <meta name="viewport" content="width=device-width,initial-scale=1">
        <title>Cedar Grove · openPractice</title><link rel="stylesheet" href="/style.css"></head>
        <body><form method="post" action="/"><input type="hidden" name="token" value="{token}">
        <header><div class="brand"><span>✚</span>openPractice</div><nav>{navigation}</nav></header>
        <main>{notice}{render(lab)}</main><footer>v0.3.0 preview · Synthetic records only · Sign out to reset</footer>
        </form></body></html>"""
