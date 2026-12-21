"""Independent single-facility staffing scenarios for the synthetic staff view."""

from datetime import timedelta

from open_practice.parallel_rounds import Clinician, Need
from open_practice.rounds_eligibility import Credential, assess
from practice import PRACTICE, SITES, require
from rounds import PROVIDER, WEEK


SECOND = "Dr. Vale"
RELIEF = "Dr. Reed"
WEDNESDAY = WEEK + timedelta(days=2)
SERVICE = "follow-up"
HEADING = "One or two clinicians?"
EXPLANATION = ("Each scenario gives one facility the full morning block from the office. "
               "Compare sites separately. These hours cannot be combined or booked here.")


def _credentials(site):
    return (Credential(PRACTICE, site, SERVICE, PROVIDER, WEEK),
            Credential(PRACTICE, site, SERVICE, SECOND, WEEK, active=site != "S2"),
            Credential(PRACTICE, site, SERVICE, RELIEF, WEEK, expires=WEDNESDAY))


def compare(data, site, *, leave=()):
    """Compare provider caps with the same requests, dates, permissions and travel."""
    require(site in SITES)
    block, day = (data.first, WEEK) if site in data.baseline[0] else (data.second, WEDNESDAY)
    require(site in block.eligible_sites and block.start == block.end == "office")
    outbound = data.travel.get(("office", site))
    inbound = data.travel.get((site, "office"))
    setup = data.overhead.get(site)
    if None in (outbound, inbound, setup):
        return None
    # All three fixture clinicians would use the same office and facility entrance.
    roster = tuple(Clinician(name, 540, 540 + block.minutes, before=outbound + setup,
                             after=inbound + block.buffer, transition=block.transition,
                             confirmed=name != RELIEF) for name in (PROVIDER, SECOND, RELIEF))
    needs = tuple(Need(v.id, v.minutes) for v in data.visits if v.site == site)
    leave = tuple(leave)
    permissions = _credentials(site)
    return tuple(assess(PRACTICE, site, day, SERVICE, roster, needs, permissions,
                        leave=leave, cap=limit).preview for limit in (1, 2))


def _summary(data, site):
    comparison = compare(data, site)
    if comparison is None:
        return "Travel or setup needs review."
    one, pair = comparison
    total = len(pair.assignments) + len(pair.pending)
    if not total:
        return "No requests."
    summary = (f"{pair.rostered} rostered · {pair.eligible} eligible · {pair.available} confirmed. "
               f"One clinician fits {len(one.assignments)} of {total}. "
               f"Up to two fit {len(pair.assignments)} of {total}.")
    for provider, usable in pair.capacity.items():
        used = sum(a.end - a.start for a in pair.assignments if a.provider == provider)
        if used:
            summary += f" {provider} · {used} of {usable} patient minutes."
    if pair.pending:
        summary += f" {len(pair.pending)} still waiting."
    return summary


def staffing_lines(planner, data):
    require(planner.check("schedule") and planner.check("review"))
    lines = [EXPLANATION]
    for day, block, sites in zip(("Monday", "Wednesday"), (data.first, data.second), data.baseline):
        for site in sites:
            lines.append(f"{SITES[site]} · {day} · {block.minutes} min. " + _summary(data, site))
    require(planner.check("schedule") and planner.check("review"))
    return lines
