"""Practice capacity and facility confirmation screens for Willow Court."""
from components import button, check, grid, line, panel, title, toolbar
from cover_views import staff_cover
from day_example import OPEN_DAY
from published_example import OPERATOR, SITE
from published_views import resident_name


def _summary(row, remaining):
    if row.segment is None:
        return row.reason
    if remaining is None:
        return f"{row.segment.minutes} visit min"
    if row.day not in remaining:
        return "Unpublished"
    return f"{remaining[row.day]} of {row.segment.minutes} min free"


def standing(lab):
    grant = lab.wednesday.provider_access()
    example = lab.standing
    book = example.book
    remaining = {s.day: s.minutes for s in book.remaining} if book else None
    schedule = example.schedule()
    details = "".join(line(f"{row.day:%a %b %d} · {row.mode}", _summary(row, remaining))
                      for row in schedule if example._future(row.day))
    if book:
        confirmed = sum(v.within(lab.roster.active_period(v.practice, OPERATOR, SITE, v.resident))
                        for v in example.confirmed_visits(schedule))
        held = len(book.bookings) - confirmed
        actions = (line("Confirmed visits", confirmed)
                   + line("Held for review", held)
                   + "<p>Choose Willow Court in My Accounts, then Recurring rounds.</p>")
    elif example.publishable(schedule, grant):
        actions = ("<p>Only confirmed dates are published. Leave and unconfirmed Fridays stay unavailable.</p>"
                   + button("Publish standing rounds", "publish-series"))
    else:
        actions = "<p>Check future availability and scheduling access for the full series.</p>"
    cover = staff_cover(example) if book else ""
    if lab.round_day.started:
        actions += "<p>Monday rounds are underway. New bookings are closed for this date.</p>"
    if book and lab.round_day.can_open(grant):
        actions += button("Monday progress", OPEN_DAY)
    if lab.wednesday.provider_access() != grant:
        raise PermissionError
    return (title("Willow Court · Dr. Lee", "Standing rounds",
                  "Each block starts at 9 AM. Driving takes 45 minutes, with 5 minutes for setup "
                  "and a 10-minute buffer. Visits start at 9:30 AM.")
            + grid(panel("Time for visits", details)
                   + panel("Published dates" if book else "Review availability", actions))
            + cover + button("Back to route", "back", "secondary"))


def _date_item(row):
    day = row.need.day
    if row.status == "existing":
        return line(f"{day:%a, %b %d}", "Already booked or requested")
    detail = row.reason
    if row.segment:
        detail = f"{row.segment.mode.capitalize()} · {row.need.minutes} min available"
    return check("skip", day.isoformat(), f"Skip {day:%a, %b %d}", detail, row.status == "skipped")


def dates_panel(rows, published, controls):
    available = sum(row.status == "available" for row in rows)
    pending = sum(row.status == "pending" for row in rows)
    actions = button("Update preview", "preview")
    if published and available:
        actions += button("Review available visits", "review-series")
    return (toolbar(controls + actions)
            + panel(f"{available} available · {pending} pending",
                    "<p>Select dates to skip, then update the preview. Changing the resident "
                    "or pattern clears skipped dates.</p>" + "".join(_date_item(row) for row in rows)))


def confirm_series(lab):
    _, visits = lab.standing.reviewed()
    rows = "".join(line(f"{v.start:%a %b %d}", f"{v.start:%H:%M} – {v.end:%H:%M} · {v.provider}")
                   for v in visits)
    return (title("Willow Court", "Confirm recurring visits",
                  "Only the dates below will be booked. Pending and skipped dates stay out of the calendar. "
                  "Separate requests remain open.")
            + panel(resident_name(visits[0].resident), rows + button(
                "Book 1 visit" if len(visits) == 1 else f"Book {len(visits)} visits", "book-series"))
            + button("Back to preview", "back", "secondary"))
