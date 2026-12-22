"""Staff confirmation of a single on-demand office shift in the synthetic practice."""

from dataclasses import dataclass
from datetime import date

from practice import NOW, PRACTICE, ROSTERS, require
from rounds import PROVIDER
from weekly_requests import weekly_pattern


HEADING = "On-demand Friday coverage"
OPTIONS = (60, 120)
DATES = weekly_pattern(NOW.date(), 4).dates()
NOTE = (f"{PROVIDER} · Start at 09:00 UTC from the office and return there. "
        "Confirm a separate block for each date. Changing coverage never books or cancels a visit.")


@dataclass(frozen=True)
class Coverage:
    day: date
    minutes: int = 0
    revision: int = 0


def _authorize(planner):
    require(planner.check("schedule") and planner.check("review"))


def _latest(db):
    latest = {day: Coverage(day) for day in DATES}
    for row in db.execute("SELECT day, minutes, revision FROM friday_coverage "
                          "WHERE practice=? AND provider=? ORDER BY revision", (PRACTICE, PROVIDER)):
        day = date.fromisoformat(row["day"])
        if day in latest:
            latest[day] = Coverage(day, row["minutes"], row["revision"])
    return latest


def shifts(planner):
    _authorize(planner)
    with planner.practice.connection() as db:
        result = _latest(db)
    _authorize(planner)
    return result


def _requested(planner):
    rows = planner.practice.requests.review_rows(planner, PRACTICE, ROSTERS)
    return {row.day for _, row, _ in rows if row.day in DATES}


def change(planner, expected, minutes):
    _authorize(planner)
    require(type(expected) is Coverage and expected.day in DATES)
    require(type(minutes) is int and minutes in (0, *OPTIONS) and minutes != expected.minutes)
    with planner.practice.connection() as db:
        db.execute("BEGIN IMMEDIATE")
        require(_latest(db)[expected.day] == expected)
        require(not minutes or expected.day in _requested(planner))
        db.execute("INSERT INTO friday_coverage(practice,provider,day,minutes,actor,created) VALUES(?,?,?,?,?,?)",
                   (PRACTICE, PROVIDER, expected.day.isoformat(), minutes, planner.session._actor, NOW.isoformat()))
        _authorize(planner)


def choices(planner):
    pending = _requested(planner)
    for day, current in shifts(planner).items():
        if day not in pending and not current.minutes:
            continue
        status = f"{current.minutes} minutes confirmed" if current.minutes else "Unconfirmed"
        commands = []
        if day in pending:
            for minutes in OPTIONS:
                if minutes != current.minutes:
                    label = f"Confirm {minutes} min · {day:%b %d}"
                    commands.append((label, lambda c=current, m=minutes: change(planner, c, m)))
        if current.minutes:
            label = f"Withdraw coverage · {day:%b %d}"
            commands.append((label, lambda c=current: change(planner, c, 0)))
        yield f"{day:%a %b %d} · {status}", commands
