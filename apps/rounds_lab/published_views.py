"""Staff plan for one Wednesday and Willow Court's own calendar."""
from components import button, check, dropdown, grid, line, metric, panel, title, toolbar
from cover_views import facility_cover
from day_example import OPEN_DAY
from published_example import MODES, ORIGINS, SOURCES
from rebook_example import OUTCOMES

WEDNESDAY = "Willow Court · Wednesday, January 6"
CALENDAR = "Round calendar"
WILLOW = "Willow Court"


def resident_name(ref):
    return f"Resident {ref}"


def _controls(example):
    if example.book:
        return ""
    origins = ORIGINS if example.home_allowed else {"office": ORIGINS["office"]}
    return (toolbar(dropdown("departure", "Start from", origins, example.origin)
                    + dropdown("mode", "Round type", MODES, example.mode)
                    + dropdown("travel", "Travel evidence", SOURCES, example.source)
                    + button("Update capacity", "estimate"))
            + button("Withdraw home permission" if example.home_allowed else "Allow home departure",
                     "consent", "secondary"))


def _provider_status(example):
    if not example.book:
        return (line("Window", MODES[example.mode])
                + "<p>Update capacity after changing any setting. Publishing reserves this sample "
                "window for Willow Court. Its coordinator can then book residents.</p>"
                + button("Publish sample round", "publish"))
    booked = len(example.current())
    held = sum(r.status == "booked" for r in example.book.receipts) - booked
    waiting, held_requests = example.pending_counts()
    return (line("Available", f"{example.book.remaining} min")
            + line("Current bookings", booked) + line("Extra requests", waiting)
            + line("Requests held for review", held_requests)
            + line("Bookings held for review", held)
            + "<p>Open My Accounts, then Willow Court and Round calendar to schedule residents. "
            "Visits held after a transfer keep their reserved time.</p>"
            + button("Review Friday coverage", "friday"))


def publication(lab, clock):
    example = lab.wednesday
    example.provider_access()
    plan = example.estimate()
    heading = "Round published" if example.book else "Set up a round"
    lead = (title(WEDNESDAY, heading,
                  "Dr. Choi has 9:00 AM to 11:00 AM, including both drives, setup and a 15-minute buffer. "
                  "The return to the office takes longer from 10:00 AM onward.")
            + _controls(example))
    if plan is None:
        body = panel("Travel needs review", "<p>Provide a dated return estimate or reviewed allowance "
                     "before publishing.</p>")
    else:
        timing = (line("Outbound drive", f"{plan.outbound} min")
                  + line("Setup", "5 min")
                  + line("Return allowance", f"{plan.inbound} min")
                  + line("Return by", clock(plan.return_at))
                  + line("Protected buffer", "15 min"))
        if plan.fallback:
            timing += "<p>Using a reviewed fallback. Travel time remains uncertain.</p>"
        visits = (metric("Patient time", f"{plan.minutes} min")
                  + line("Visit window", f"{clock(plan.start)} – {clock(plan.start + plan.minutes)}")
                  + _provider_status(example))
        body = grid(panel("Two-hour block", timing) + panel(WILLOW, visits))
    example.provider_access()
    return lead + body + button("Back to route", "back", "secondary")


def _appointments(example, rows, outcomes):
    content = ""
    for row in rows:
        label = resident_name(row.resident)
        if row in outcomes:
            label += " · " + OUTCOMES[outcomes[row]]
        content += line(label, f"{row.start:%a %b %d, %H:%M} – {row.end:%H:%M} · {row.provider}")
    if not rows:
        content = "<p>No visits booked yet.</p>"
    if example.saved:
        content += button("Verify prepared list", "collect", "secondary")
    elif rows:
        content += button("Prepare visit list", "prepare", "secondary")
    return panel("Booked visits", content)


def _requests(choices, pending):
    content = ""
    for resident, (need, _) in choices.items():
        detail = f"{need.minutes} min" if need.minutes else "Estimate needed"
        content += check("visit", resident, resident_name(resident), detail)
    if choices:
        content += ("<p>Visits fill in request order. Extra visits and those without estimates "
                    "stay pending for practice review.</p>" + button("Book or request selected", "reserve"))
    else:
        content = "<p>Add more residents to rounds from the roster.</p>"
    if pending:
        content += "<h3>Awaiting review</h3>"
        content += "".join(line(resident_name(person), reason) for person, reason in pending.items())
    return panel("Outstanding requests", content)


def calendar(lab, clock):
    example = lab.wednesday
    grant = example.facility_access()
    selection = lab.selection
    # Read replacement options first so a transfer during the comparison
    # also filters the calendar. Recheck the proposal after the calendar read.
    cover = lab.standing.cover
    proposal = cover.listing()
    # Resolve outcomes before reading appointments and pending requests.
    # A transfer during this lookup must filter the current response.
    outcomes = lab.round_day.outcomes() or {}
    rows = ()
    if example.book:
        content, rows = _published(lab, clock, outcomes)
    elif lab.standing.book:
        rows = example.calendar.entries(lab.session, lab.selection)
        content = title(WILLOW, CALENDAR, "Standing rounds start on January 11.")
        if example.notice:
            content += f'<p role="status">{example.notice}</p>'
        content += _appointments(example, rows, outcomes)
    else:
        content = title(WEDNESDAY, CALENDAR, "No published window yet. You can still request rounds.")
    content += facility_cover(cover, proposal, rows)
    if lab.round_day.covered(grant, rows):
        content += button("Monday progress", OPEN_DAY)
    if lab.selection != selection or example.facility_access() != grant:
        raise PermissionError
    return content + button("Back to roster", "back", "secondary")


def _published(lab, clock, outcomes):
    example = lab.wednesday
    segment = example.book.segment
    proposals = lab.relief.portal.listings(lab.session, lab.selection)
    rows, choices, pending = example.calendar_data()
    details = (f"{MODES[segment.mode]} · {clock(segment.start)} – {clock(segment.start + segment.minutes)} "
               f"· {example.book.remaining} min available")
    content = title(WILLOW, CALENDAR, "Wednesday, January 6 · " + details)
    if example.notice:
        content += f'<p role="status">{example.notice}</p>'
    if proposals:
        content += _decisions(proposals, pending)
    return content + grid(_appointments(example, rows, outcomes) + _requests(choices, pending)), rows


def _decisions(proposals, pending):
    rows = ""
    for item in proposals:
        visit = item.visit
        if visit.resident not in pending:
            continue
        pending.pop(visit.resident)
        name = resident_name(visit.resident)
        rows += (line(name, f"{visit.start:%a %b %d, %H:%M} – {visit.end:%H:%M} · {visit.provider}")
                 + button(f"Accept for {name}", "accept-" + item.token)
                 + button(f"Decline for {name}", "decline-" + item.token, "secondary"))
    if not rows:
        return ""
    return panel("Friday offers", "<p>Accept to book. Declining leaves the request open.</p>" + rows)


def _coverage_options(options):
    rows = ""
    for option in options:
        if option.travel:
            drive = option.travel.outbound + option.travel.inbound
            summary = f"{option.segment.minutes} min for visits · {drive} min driving"
            if option.reason:
                summary += " · " + option.reason
        else:
            summary = option.reason
        rows += line(option.provider, summary)
    return panel("Provider comparison", "<p>Each 90-minute block includes both drives, five minutes "
                 "of setup and a ten-minute buffer.</p>" + rows)


def _decided(friday):
    rows = ""
    for offer, covered in friday.history():
        if not covered:
            if offer.status != "declined":
                rows += line("Held for practice review", f"{offer.end - offer.start} min reserved")
            continue
        label = offer.status.capitalize()
        if offer.status == "proposed":
            label = "Awaiting facility"
        rows += line(resident_name(offer.need.patient), label)
    return panel("Offer history", rows) if rows else ""


def _offer_actions(friday, chosen, requests, grant):
    actions = ""
    available = []
    if not friday.confirmed:
        actions = button("Confirm Friday availability", "confirm")
    elif chosen:
        if not friday.covers(grant, chosen.segment):
            return "<p>Your scheduling access ends before this visit window closes.</p>"
        remaining = friday.book.remaining if friday.book else chosen.segment.minutes
        actions = line("Available", f"{remaining} min")
        available = [n for n in chosen.fits if n.minutes <= remaining]
        for need in available:
            actions += button(f"Offer Friday to {need.patient}", "offer-" + need.patient)
    if not requests:
        actions += "<p>No additional requests with verified durations are ready for an offer.</p>"
    elif not friday.confirmed:
        actions += "<p>Confirm an eligible provider’s availability before offering a visit.</p>"
    elif not available:
        actions += "<p>No matching visit fits. Requests remain open for practice review.</p>"
    return actions


def friday_coverage(lab):
    grant = lab.wednesday.provider_access()
    selection = lab.selection
    friday = lab.relief
    options, requests = friday.comparison()
    chosen = friday.selected(options)
    actions = _offer_actions(friday, chosen, requests, grant)
    recommendation = chosen.provider if chosen else "On demand"
    content = (title("Willow Court · Friday, January 8", "Friday coverage",
                     "Review overflow from Wednesday. An offer holds time until the facility responds. "
                     "Unverified durations stay in the queue.")
               + grid(_coverage_options(options) + panel(recommendation, actions))
               + _decided(friday) + button("Back to Wednesday", "back", "secondary"))
    if lab.selection != selection or lab.wednesday.provider_access() != grant:
        raise PermissionError
    return content
