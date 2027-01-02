"""A coordinator may book visible requests only in an explicitly published fixed shift."""

import frappe

from ...registry import audit
from . import booking, rounds
from .api import section
from .store import fingerprint


def _published(v, site):
    allowed = v.account.get("book_sites")
    facility = v.policy["sites"].get(site, {})
    dates = facility.get("published_days")
    capacity = facility.get("capacity", ())
    if (
        not isinstance(allowed, list)
        or site not in allowed
        or not isinstance(dates, list)
        or not facility.get("location")
        or facility.get("additional_providers")
        or len(capacity) != 1
        or capacity[0]["mode"] != "fixed"
        or capacity[0]["confirmed"] is not True
    ):
        return set()
    until = min(v.account["expires"], v.account["sites"].get(site, 0))
    result = set()
    for day in rounds.dates(v.policy, site):
        start, end = rounds.interval(v, site, day)
        if day.isoformat() in dates and v.db.now < start < end <= until:
            result.add(day.isoformat())
    return result


def _offers(v, site, members, selected=None):
    days = _published(v, site)
    if selected is not None:
        days.intersection_update([selected])
    if not days:
        return {}
    visible = rounds.visible_requests(v, site, members)
    if not visible:
        return {}
    windows, _, state = rounds.site_windows(v, site, [], None)
    offers = {}
    for shift in windows:
        day = shift.day.isoformat()
        if day not in days or shift.mode != "fixed" or not shift.confirmed:
            continue
        requests = {k: r for k, r in visible.items() if r.get("day") in (None, day)}
        preview = ([shift], [], [row for row in state if row[0] == day])
        result = booking.proposal(v, site, requests, preview=preview)
        if result:
            signature, _, assigned = result
            digest = fingerprint([signature, day, visible, v.account["expires"], v.account["sites"][site]])
            offers[day] = (digest, assigned, len(visible) - len(assigned))
    return offers


def append_options(v, site, members, sections):
    actions = [
        v.button(f"Review fixed shift · {day}", "fixed_review", {"site": site, "day": day, "digest": digest})
        for day, (digest, _, _) in _offers(v, site, members).items()
    ]
    if actions:
        sections.append(section("Published rounds", actions=actions))


def _review(v, site, members, data, assigned, pending):
    day = data["day"]
    facility = v.policy["sites"][site]
    (window,) = facility["capacity"]
    hour, minute = divmod(window["start"], 60)
    lines = [f"{day} · {hour:02d}:{minute:02d} · {v.zone}"]
    for item in assigned.values():
        label = members[item["resident"]]["label"]
        lines.append(f"{item['slot']} · {label} · {item['minutes']} min")
    lines.append(f"{len(assigned)} to book · {pending} still pending")
    lines.append(
        f"Reserves the full {window['minutes']}-minute shift, including travel, setup and unused time."
    )
    actions = [
        v.button("Back to roster", "site", site),
        v.button(f"Confirm fixed shift · {day}", "fixed_confirm", data),
    ]
    rounds._audit_roster(v, site, [item["resident"] for item in assigned.values()])
    return v.render("Review fixed shift", [section(facility["label"], lines, actions)])


def handle(v, command, data):
    if command not in {"fixed_review", "fixed_confirm"}:
        raise frappe.PermissionError
    site, day = data["site"], data["day"]
    members = rounds._roster(v, site)
    offer = _offers(v, site, members, day).get(day)
    if not offer or offer[0] != data["digest"]:
        raise frappe.PermissionError
    _, assigned, pending = offer
    if command == "fixed_review":
        return _review(v, site, members, data, assigned, pending)

    actor = audit.PortalViewer(v.db.practice, v.policy["office"], fingerprint([v.user, site]), "membership")
    booking._save(v, site, actor, assigned)
    count = len(assigned)
    noun = "visit" if count == 1 else "visits"
    v.message = f"Booked {count} {noun} for {v.policy['sites'][site]['label']}."
    return rounds.facility(v, "site", site)
