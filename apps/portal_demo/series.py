"""Read-only weekly alternatives for a saved roster in the synthetic portal."""

from open_practice.group_scheduling import Need, Segment
from open_practice.patient_portal.roster_series import RosterSeries, SeriesDemand, Supply
from weekly_requests import ROUND_DAYS, weekly_pattern
from practice import NOW, require


WEEKLY = "Weekly rounds preview"
SUMMARY = ("Compare three Mondays, Wednesdays or on-demand Fridays for the saved draft. "
           "These examples use 30 patient minutes after travel and setup. "
           "They assume unconfirmed Fridays and do not show actual staff coverage. "
           "Choose Request only for one date or Submit saved draft for undated visits. "
           "Choose one weekday for three dates or Monday and Wednesday for six dates per resident. "
           "The practice reviews every requested date, including overflow. No time is reserved.")


def _alternative(form, weekday):
    pattern = weekly_pattern(NOW.date(), weekday)
    flexible = weekday in (0, 2)

    def read(grant, periods):
        # Each site has its own synthetic pool of remaining minutes, shared across residents.
        provider = "demo-" + grant.site
        minutes = {ref: value for ref, value, waiting in form.rows if not waiting}
        demand = tuple(SeriesDemand(p, Need(p.resident, "follow-up", minutes[p.resident]), pattern)
                       for p in periods)
        capacity = tuple(Segment(day, provider, 30, mode="flexible" if flexible else "on-demand",
                                 confirmed=flexible, start=540) for day in pattern.dates())
        return Supply(grant.practice, grant.subject, grant.site, "UTC", demand, capacity)

    series = RosterSeries(form.queue.store, form.queue.roster, read=read,
                          eligible=lambda d, s: s.provider == "demo-" + d.admission.site)
    return series.preview(form.session, form.selection, form.draft.residents)


def weekly_preview(form):
    if form.review or not form.draft.residents:
        return ()

    def check():
        form.session.require(form.selection, "coordinate")
        require(form.queue.draft(form.session, form.selection) == form.draft)

    check()
    lines = [SUMMARY]
    for weekday in ROUND_DAYS:
        grouped = {}
        for row in _alternative(form, weekday):
            key = row.need.patient, row.need.minutes, row.reason
            grouped.setdefault(key, []).append(row.need.day.strftime("%a %b %d"))
        for (ref, minutes, reason), dates in grouped.items():
            lines.append(f"Resident {ref} · {minutes} min · {', '.join(dates)} · {reason}")
    check()
    return lines
