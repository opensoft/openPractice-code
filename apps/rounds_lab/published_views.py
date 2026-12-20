"""Staff plan for one Wednesday and Willow Court's own calendar."""
from components import button, check, dropdown, grid, line, metric, panel, title, toolbar
from published_example import MODES, ORIGINS, SOURCES

WEDNESDAY = "Willow Court · Wednesday, January 6"
CALENDAR = "Round calendar"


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
            "Visits held after a transfer keep their reserved time.</p>")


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
        body = grid(panel("Two-hour block", timing) + panel("Willow Court", visits))
    example.provider_access()
    return lead + body + button("Back to route", "back", "secondary")


def _appointments(example, rows):
    content = "".join(line(resident_name(row.resident),
                           f"{row.start:%H:%M} – {row.end:%H:%M} · {row.provider}") for row in rows)
    if not rows:
        content = "<p>No visits booked yet.</p>"
    if example.saved:
        content += button("Verify prepared list", "collect", "secondary")
    elif rows:
        content += button("Prepare visit list", "prepare", "secondary")
    return panel("Booked visits", content)


def _requests(example):
    choices, pending = example.choices()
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
    back = button("Back to roster", "back", "secondary")
    if not example.book:
        return title(WEDNESDAY, CALENDAR, "No published window yet. You can still request rounds.") + back
    segment = example.book.segment
    outstanding = _requests(example)
    rows = example.calendar.entries(lab.session, lab.selection)
    details = (f"{MODES[segment.mode]} · {clock(segment.start)} – {clock(segment.start + segment.minutes)} "
               f"· {example.book.remaining} min available")
    content = title(WEDNESDAY, CALENDAR, details)
    if example.notice:
        content += f'<p role="status">{example.notice}</p>'
    content += grid(_appointments(example, rows) + outstanding)
    if example.facility_access() != grant:
        raise PermissionError
    return content + back
