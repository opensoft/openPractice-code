"""Staff comparison and the facility's single-date decision."""
from components import button, line, panel


def _comparison(options, can_offer):
    content = ""
    for option in options:
        detail = option.reason
        if option.segment:
            minutes = option.travel.outbound + option.travel.inbound
            detail = f"All times fit · {minutes} min driving"
        content += line(option.provider, detail)
        if can_offer and option.segment:
            content += button("Offer " + option.provider, "substitute-" + option.provider)
    return content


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
        return panel(heading, content + line(status, offer.segment.provider))
    if not allowed or (offer and state == "proposed" and
                       not any(o.segment == offer.segment for o in options)):
        return panel(heading, content + "<p>Visits held for practice review.</p>")
    if state == "proposed":
        content += line("Awaiting Willow Court", offer.segment.provider)
    elif state == "declined":
        content += line("Declined", offer.segment.provider)
    content += "<p>Cover all original times with one provider. The facility must approve the change.</p>"
    return panel(heading, content + _comparison(options, state != "proposed"))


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
    rows = "".join(line(f"Resident {v.resident}", f"{v.start:%H:%M} – {v.end:%H:%M}") for v in visits)
    return panel("Replacement provider",
                 f"<p>{first.start:%A, %B %d} · {first.provider} can cover all listed visits at their "
                 "original times. Declining leaves them on hold.</p>" + rows
                 + button("Accept replacement", "cover-accept-" + token)
                 + button("Decline replacement", "cover-decline-" + token, "secondary"))
