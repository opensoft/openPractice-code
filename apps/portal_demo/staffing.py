"""Independent single-facility staffing scenarios for the synthetic staff view."""

from datetime import timedelta

from open_practice.parallel_rounds import Clinician, Need
from open_practice.rounds_eligibility import Credential, Equipment, assess
from practice import PRACTICE, SITES, require
from rounds import PROVIDER, WEEK


SECOND = "Dr. Vale"
RELIEF = "Dr. Reed"
WEDNESDAY = WEEK + timedelta(days=2)
SERVICE = "follow-up"
KIT = "shared-kit"
HEADING = "One or two clinicians?"
EXPLANATION = ("Each scenario gives one facility the full morning block from the office. "
               "Compare sites separately. These hours cannot be combined or booked here.")


def _credentials(site):
    return (Credential(PRACTICE, site, SERVICE, PROVIDER, WEEK),
            Credential(PRACTICE, site, SERVICE, SECOND, WEEK, active=site != "S2"),
            Credential(PRACTICE, site, SERVICE, RELIEF, WEEK, expires=WEDNESDAY))


def available_sites(provider, day, service=SERVICE):
    """Dated fixture credentials for a clinician with a separate confirmed shift."""
    return frozenset(site for site in SITES if any(
        c.provider == provider and c.practice == PRACTICE and c.site == site
        and c.service == service and c.valid(day) for c in _credentials(site)))


def _window(data, site):
    require(site in SITES)
    return (data.first, WEEK) if site in data.baseline[0] else (data.second, WEDNESDAY)


def compare(data, site, *, leave=(), shared_windows=None):
    """None means no kit needed. An empty calendar means the required kit is unavailable."""
    block, day = _window(data, site)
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
    resources = () if shared_windows is None else (KIT,)
    equipment = () if shared_windows is None else tuple(shared_windows)
    needs = tuple(Need(v.id, v.minutes, resources=resources) for v in data.visits if v.site == site)
    leave = tuple(leave)
    permissions = _credentials(site)
    return tuple(assess(PRACTICE, site, day, SERVICE, roster, needs, permissions,
                        leave=leave, equipment=equipment, cap=limit).preview for limit in (1, 2))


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
    # In this alternative every visit needs exclusive use of one kit for its full duration.
    _, day = _window(data, site)
    kit = Equipment(PRACTICE, site, day, KIT, 570, 630)
    _, limited = compare(data, site, shared_windows=(kit,))
    summary += (f" With one shared kit from 09:30 to 10:30, up to two clinicians fit "
                f"{len(limited.assignments)} of {total}.")
    if limited.pending:
        summary += f" {len(limited.pending)} still need another window or equipment."
    return summary


def staffing_lines(planner, data):
    require(planner.check("schedule") and planner.check("review"))
    lines = [EXPLANATION]
    for day, block, sites in zip(("Monday", "Wednesday"), (data.first, data.second), data.baseline):
        for site in sites:
            lines.append(f"{SITES[site]} · {day} · {block.minutes} min. " + _summary(data, site))
    require(planner.check("schedule") and planner.check("review"))
    return lines
