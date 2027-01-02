"""Staff-only weekly review on the synthetic clock."""

from html import escape

import friday

from dated_capacity import HEADING as CAPACITY_HEADING, capacity_lines
from origins import alternatives
from weekly_requests import PENDING
from staffing import HEADING, staffing_lines
from rounds import PROVIDER, RETURN_MINUTES, SITES, TRIPS, date_of, signature


END_PANEL = "</section>"


def route(plan):
    stops = []
    for stop in plan.stops:
        refs = ", ".join(stop.scheduled) or "No visits fit"
        stops.append(f'<article><b>{SITES[stop.site]}</b> · {stop.patient_minutes} min<div>{refs}</div></article>')
    overflow = f'<p>Needs capacity · {", ".join(plan.pending)}</p>' if plan.pending else ""
    return ("".join(stops) + overflow
            + f"<p>{plan.drive_minutes} min driving · {plan.overhead_minutes} min setup · "
              f"{plan.buffer_minutes} min buffer · {plan.remaining_minutes} min free</p>")


def planner_page(ui, planner):
    data = planner.snapshot()
    key = signature(data)
    history = planner.history()
    current = next((r for r in history if (r["calendar"], r["timings"]) == key), None)

    def propose():
        planner.compare(key)
        ui.message = "Weekly comparison saved. Review the proposed route below."

    def review(choice):
        planner.compare(key, choice)
        ui.message = "Review saved. Confirmed calendars are unchanged."

    def record(site, index):
        summary = planner.closeout(site, index, include_return=True)
        ui.message = (f"Saved {summary.contact_minutes} patient minutes for {SITES[site]}. "
                      "Run Rebalance again to review the latest estimates.")

    content = (f'<small>Staff · {PROVIDER} · Week of Jan 4, 2027</small><h1>Plan rounds</h1>'
               '<p>Monday allows 180 minutes and Wednesday allows 120. Each block starts and ends at the office.</p>'
               f'<section><h2>{len(data.visits)} requests · {sum(v.minutes for v in data.visits)} patient minutes</h2>')
    for site, name in SITES.items():
        visits = [v for v in data.visits if v.site == site]
        detail = " · ".join(f"{v.id} ({v.minutes} min)" for v in visits)
        content += (f'<article><b>{name} · {sum(v.minutes for v in visits)} min</b>'
                    f'<div>{detail}</div></article>')
    content += '<p>Rebalance simulates the Monday job using the saved requests and reviewed history.</p>'
    content += ui.button("Rebalance week", propose) + END_PANEL
    requests = planner.weekly_requests()
    if requests:
        content += (f'<section><h2>{PENDING}</h2><p>These dates await review outside the undated route plan.</p>'
                    + "".join(f"<article>{escape(line)}</article>" for line in requests) + END_PANEL)
        proposals = []
        lines = capacity_lines(planner, data, include_weeks=True, proposals=proposals)
        content += f"<section><h2>{CAPACITY_HEADING}</h2>"
        content += "".join(f"<article>{escape(line)}</article>" for line in lines)
        for proposal in proposals:
            content += ui.button(proposal.label(), lambda p=proposal: p.confirm(planner))
        content += END_PANEL
    options = list(friday.choices(planner))
    if options:
        content += f"<section><h2>{friday.HEADING}</h2><p>{escape(friday.NOTE)}</p>"
        for label, commands in options:
            content += f"<h3>{escape(label)}</h3>"
            content += "".join(ui.button(name, action, "light") for name, action in commands)
        content += END_PANEL
    if current:
        result = data.compare()
        content += (f'<section><small>Weekly proposal · {current["status"].title()}</small>'
                    f'<h2>{result.saved_minutes} minutes of driving saved</h2>'
                    '<p>Willow Court stays on Monday. Approval records a preference only.</p>')
        for day, before, after in zip(("Monday", "Wednesday"), result.baseline, result.proposal):
            old = " → ".join(SITES[s] for s in before.order)
            content += (f'<h3>{day}</h3><p>Current · {old} · {before.drive_minutes} min driving</p>'
                        '<small>Proposed route</small>' + route(after))
        if current["status"] == "pending":
            content += '<div class="buttons">' + ui.button("Approve proposal", lambda: review("approve"))
            content += ui.button("Decline", lambda: review("decline"), "light") + '</div>'
        content += END_PANEL
        for heading, lines in alternatives(planner, data, result):
            content += (f'<section><h3>{heading}</h3><p>Preview only. Approval keeps the office endpoints.</p>'
                        + "".join(f"<article>{line}</article>" for line in lines) + END_PANEL)
    elif history:
        content += '<p role="status">Requests or estimates changed. Run Rebalance to see a current comparison.</p>'
    content += ('<h2>Review prior rounds</h2><p>Confirm three fictional closeouts at a site to learn its '
                'visit, setup and drive times in each direction. Each prior round included all four residents.'
                '</p><div class="grid">')
    for site, name in SITES.items():
        index = planner.recorded(site)
        contact = next(v.minutes for v in data.visits if v.site == site)
        content += (f'<section><small>{index} of 3 reviewed</small><h3>{name}</h3>'
                    f'<b>Forecast · {contact} min per resident</b>'
                    f'<p>{data.travel["office", site]} min drive in · {data.overhead[site]} min setup · '
                    f'{data.travel[site, "office"]} min drive back</p>')
        if index < len(TRIPS):
            drive, setup, minutes = TRIPS[index]
            back = RETURN_MINUTES[index]
            day = date_of(site, index).strftime("%b %-d")
            content += (f'<article>Actuals · {day}, 2026<div>{minutes} min each · {drive} min drive in · '
                        f'{setup} min setup · {back} min drive back</div></article>')
            content += ui.button("Confirm " + name + " closeout", lambda s=site, i=index: record(s, i), "light")
        elif planner.recorded(site, returns=True) < 3:
            content += ('<small>Return drive still uses the default. Start a fresh demo and confirm '
                        'three return trips here to learn that direction.</small>')
        else:
            content += '<small>Forecast updated from history</small>'
        content += END_PANEL
    content += '</div>'
    content += (f"<section><h2>{HEADING}</h2>"
                + "".join(f"<article>{line}</article>" for line in staffing_lines(planner, data)) + END_PANEL)
    return content + review_history(history, current)


def review_history(history, current):
    content = ""
    if history:
        content += '<section><h2>Review history</h2>'
        for row in history:
            status = row["status"]
            if row != current and status == "pending":
                status = "superseded"
            content += (f'<article>{row["calendar"]} requests · {row["timings"]} measurements · '
                        f'<b>{status.title()}</b></article>')
        content += END_PANEL
    return content
