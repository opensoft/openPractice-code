"""Staff comparison and the facility's single-date decision."""
from components import button, line, panel
from cover_example import TEAM, WINDOWS


def _providers(assignment):
    if isinstance(assignment, tuple):
        return f"{assignment[0].provider} and {assignment[-1].provider}"
    return assignment.provider


def _comparison(options):
    content = ""
    for option in options.individuals:
        detail = option.reason
        if option.segment:
            minutes = option.travel.outbound + option.travel.inbound
            detail = f"All times fit · {minutes} min driving"
        content += line(option.provider, detail)
        if option.segment:
            content += button("Offer " + option.provider, "substitute-" + option.provider)
    return content


def _team(cover, originals, options):
    if len(originals) < 2:
        return ""
    content = ""
    if cover.short_windows:
        content += "<p>Dr. Kim can see patients until 9:45 AM. Dr. Choi can begin at 9:45 AM.</p>"
    if options.team:
        team = options.team
        content += line("Two clinicians", f"{team.driving} min driving in total")
        for visit in cover.assigned_visits(originals, team.segments):
            content += line(f"Resident {visit.resident}", _timing(visit))
        content += button("Offer both clinicians", TEAM)
    elif not options.choices():
        content += "<p>No complete replacement fits. All visits stay on hold.</p>"
    label = "Restore full windows" if cover.short_windows else "Simulate shorter windows"
    return content + button(label, WINDOWS, "secondary")


def _timing(visit):
    return f"{visit.start:%H:%M} – {visit.end:%H:%M} · {visit.provider}"


def staff_cover(example):
    cover = example.cover
    originals, options, allowed = cover.staff_options()
    if not originals:
        return ""
    heading = "Monday, January 11"
    if not cover.absent:
        if not allowed:
            return ""
        return panel(heading, "<p>Try a same-day change with the existing visits.</p>"
                     + button("Simulate Dr. Lee calling out", "callout", "secondary"))
    offer = cover.book.current
    state = offer.status if offer else None
    content = line("Appointments affected", len(originals))
    if state == "accepted":
        status = "Confirmed" if len(cover.replacements()) == len(originals) else "Coverage needs review"
        return panel(heading, content + line(status, _providers(offer.segment)))
    if not allowed or (state == "proposed" and
                       (originals != offer.originals or not cover.available(originals, offer.segment))):
        return panel(heading, content + "<p>Visits held for practice review.</p>")
    if state == "proposed":
        return panel(heading, content + line("Awaiting Willow Court", _providers(offer.segment)))
    if state == "declined":
        content += line("Declined", _providers(offer.segment))
    content += "<p>Keep every original visit time. Willow Court must approve the full schedule.</p>"
    return panel(heading, content + _comparison(options) + _team(cover, originals, options))


def facility_cover(cover, listing, bookings):
    if not listing:
        return ""
    token, visits = listing
    # Both panels must use the same final admission check. Discard the
    # entire page if even one of the earlier calendar reads went stale.
    displayed = visits + bookings
    if cover.current_visits(displayed) != displayed:
        raise PermissionError
    first = visits[0]
    rows = "".join(line(f"Resident {v.resident}", _timing(v)) for v in visits)
    heading = "Replacement providers" if first.provider != visits[-1].provider else "Replacement provider"
    return panel(heading,
                 f"<p>{first.start:%A, %B %d} · Review all visits together. Times stay the same. "
                 "Declining leaves all visits on hold.</p>" + rows
                 + button("Accept replacement", "cover-accept-" + token)
                 + button("Decline replacement", "cover-decline-" + token, "secondary"))
