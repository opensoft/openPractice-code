"""Staff confirmation of independent on-demand office shifts in the synthetic practice."""

from dataclasses import dataclass
from datetime import date

from practice import NOW, PRACTICE, ROSTERS, require
from rounds import PROVIDER
from staffing import SECOND, available_sites
from weekly_requests import request_days


HEADING = "On-demand Friday coverage"
OPTIONS = (60, 120)
DATES = tuple(request_days(NOW.date(), 4))
NOTE = (f"Confirm {PROVIDER} and {SECOND} independently for eligible sites. "
        "Each starts at 09:00 UTC from the office and returns there. "
        "Compare both clinician orders and site groupings to cover more visits, then reduce driving. "
        "Changing coverage never books or cancels a visit.")


@dataclass(frozen=True)
class Coverage:
    day: date
    minutes: int = 0
    revision: int = 0
    provider: str = PROVIDER


def _authorize(planner):
    require(planner.check("schedule") and planner.check("review"))


def _latest(db, provider):
    require(provider in (PROVIDER, SECOND))
    latest = {day: Coverage(day, provider=provider) for day in DATES}
    for row in db.execute("SELECT day, minutes, revision FROM friday_coverage "
                          "WHERE practice=? AND provider=? ORDER BY revision", (PRACTICE, provider)):
        day = date.fromisoformat(row["day"])
        if day in latest:
            latest[day] = Coverage(day, row["minutes"], row["revision"], provider)
    return latest


def shifts(planner, provider=PROVIDER):
    _authorize(planner)
    with planner.practice.connection() as db:
        result = _latest(db, provider)
    _authorize(planner)
    return result


def _requested(planner, provider):
    rows = planner.practice.requests.review_rows(planner, PRACTICE, ROSTERS)
    return {row.day for site, row, _ in rows if row.day in DATES and site in available_sites(provider, row.day)}


def change(planner, expected, minutes):
    _authorize(planner)
    with planner.practice.connection() as db:
        db.execute("BEGIN IMMEDIATE")
        record_shift(db, planner, expected, minutes)


def record_shift(db, planner, expected, minutes):
    """Append one decision within the caller's coverage transaction."""
    _authorize(planner)
    require(db.in_transaction and type(expected) is Coverage and expected.day in DATES)
    require(type(minutes) is int and minutes in (0, *OPTIONS) and minutes != expected.minutes)
    require(_latest(db, expected.provider)[expected.day] == expected)
    require(not minutes or expected.day in _requested(planner, expected.provider))
    saved = db.execute("INSERT INTO friday_coverage(practice,provider,day,minutes,actor,created) VALUES(?,?,?,?,?,?)",
                       (PRACTICE, expected.provider, expected.day.isoformat(), minutes,
                        planner.session._actor, NOW.isoformat()))
    require(saved.rowcount == 1)
    current = Coverage(expected.day, minutes, saved.lastrowid, expected.provider)
    verify_coverage(db, planner, (current,))
    return current


def verify_coverage(db, planner, expected):
    """Check the complete decision after the last provider write, before commit."""
    for shift in expected:
        require(_latest(db, shift.provider)[shift.day] == shift)
    _authorize(planner)


def choices(planner):
    for provider in (PROVIDER, SECOND):
        yield from _provider_choices(planner, provider)


def _provider_choices(planner, provider):
    pending = _requested(planner, provider)
    suffix = f" · {provider}"
    for day, current in shifts(planner, provider).items():
        if day not in pending and not current.minutes:
            continue
        status = f"{current.minutes} minutes confirmed" if current.minutes else "Unconfirmed"
        commands = []
        if day in pending:
            for minutes in OPTIONS:
                if minutes != current.minutes:
                    label = f"Confirm {minutes} min · {day:%b %d}{suffix}"
                    commands.append((label, lambda c=current, m=minutes: change(planner, c, m)))
        if current.minutes:
            label = f"Withdraw coverage · {day:%b %d}{suffix}"
            commands.append((label, lambda c=current: change(planner, c, 0)))
        yield f"{day:%a %b %d} · {status}{suffix}", commands
