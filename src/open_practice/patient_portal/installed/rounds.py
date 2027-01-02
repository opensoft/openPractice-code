"""Roster demand and non-booking capacity previews in the isolated practice."""

from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

import frappe

from ...group_scheduling import GroupSchedule, Need, Segment
from ...registry import audit, sessions
from .api import section
from .store import fingerprint


def active(db, policy, site):
    return {
        ref: row
        for ref, row in policy["sites"][site]["roster"].items()
        if row["start"] <= db.now < row["until"]
    }


def current(v, site):
    valid = active(v.db, v.policy, site)
    today = datetime.fromtimestamp(v.db.now, ZoneInfo(v.zone)).date().isoformat()
    return {
        key: item
        for key, item in v.db.get("needs", site, {}).items()
        if item["resident"] in valid
        and valid[item["resident"]]["start"] == item["admission"]
        and (not item.get("day") or item["day"] >= today)
    }


def dates(policy, site):
    # The rehearsal supplies one dedicated block per site each week.
    (window,) = policy["sites"][site]["capacity"]
    monday = date.fromisoformat(policy["week"])
    return tuple(monday + timedelta(days=window["day"] + 7 * i) for i in range(3))


def interval(v, site, day):
    (window,) = v.policy["sites"][site]["capacity"]
    start = datetime.combine(day, time(), ZoneInfo(v.zone)) + timedelta(minutes=window["start"])
    return start.timestamp(), (start + timedelta(minutes=window["minutes"])).timestamp()


def request_allowed(v, site, day, member, minutes):
    # An undetermined visit can still fit at the start of patient time.
    # The coordinator's own authority must cover the whole requested shift.
    (window,) = v.policy["sites"][site]["capacity"]
    start, end = interval(v, site, day)
    earliest_end = start + 60 * (window["outbound"] + window["setup"] + minutes)
    return earliest_end <= member["until"] and end <= min(v.account["expires"], v.account["sites"][site])


def visible_requests(v, site, members):
    result = {}
    for key, request in current(v, site).items():
        if request.get("day"):
            if not request_allowed(
                v, site, date.fromisoformat(request["day"]), members[request["resident"]], request["minutes"]
            ):
                continue
        result[key] = request
    return result


def add_requests(v, site, members, command):
    if not v.selections:
        raise frappe.PermissionError
    requests = v.db.get("needs", site, {})
    existing = {(r["resident"], r["admission"], bool(r.get("day"))) for r in current(v, site).values()}
    if any((ref, members[ref]["start"], command != "standing") in existing for ref in v.selections):
        v.message = "A selected resident already has a different request. No requests were added."
        return False
    before = len(requests)
    days = dates(v.policy, site) if command == "standing" else (None,)
    for ref in v.selections:
        member = members[ref]
        if (ref, member["start"], command == "standing") in existing:
            continue
        for day in days:
            if day:
                start, _ = interval(v, site, day)
                if start <= v.db.now or not request_allowed(v, site, day, member, member["minutes"]):
                    raise frappe.PermissionError
            when = day.isoformat() if day else None
            key = fingerprint([site, ref, member["start"], when or "request", v.policy["week"]])
            requests.setdefault(
                key,
                dict(
                    resident=ref,
                    admission=member["start"],
                    minutes=member["minutes"],
                    day=when,
                    submitted=v.db.now,
                    by=v.user,
                ),
            )
    if len(requests) != before:
        v.db.put("needs", site, requests)
        v.db.revise()
    v.message = f"{len(requests) - before} new requests. Practice review is required. No time is reserved."
    return True


def facility(v, command, data):
    site = data["site"] if isinstance(data, dict) else data
    if site not in v.policy["sites"] or v.account["sites"].get(site, 0) <= v.db.now:
        raise frappe.PermissionError
    members = active(v.db, v.policy, site)
    draft = v.db.get("draft", site, dict(revision=0, entries={}))
    saved = {
        ref for ref, start in draft["entries"].items() if ref in members and members[ref]["start"] == start
    }
    if command != "site":
        if (
            data["revision"] != draft["revision"]
            or data["roster"] != fingerprint(members)
            or not set(v.selections) <= members.keys()
        ):
            raise frappe.PermissionError
        if command == "draft":
            saved = set(v.selections)
            v.message = "Saved for the next shift."
        elif command == "clear":
            saved.clear()
            v.message = "Shared draft cleared."
        elif add_requests(v, site, members, command):
            saved.difference_update(v.selections)
        else:
            return facility(v, "site", site)
        draft = dict(revision=draft["revision"] + 1, entries={ref: members[ref]["start"] for ref in saved})
        v.db.put("draft", site, draft)
    requests = visible_requests(v, site, members)
    options, choices = v.select(
        ((ref, f"{m['label']} · {m['minutes']} min") for ref, m in members.items()), checked=False
    )
    for option in choices:
        option["checked"] = options[option["ref"]] in saved
    context = dict(site=site, revision=draft["revision"], roster=fingerprint(members))
    days = ", ".join(f"{d:%a %b %d}" for d in dates(v.policy, site))
    actions = [
        v.button(label, op, context, options=options)
        for label, op in (
            ("Save for next shift", "draft"),
            ("Add to rounds", "request"),
            ("Request three weekly rounds", "standing"),
        )
    ]
    viewer = audit.PortalViewer(v.db.practice, v.policy["office"], fingerprint([v.user, site]), "membership")
    audit.record_portal_response(
        viewer,
        practice_id=v.db.practice,
        office_id=v.policy["office"],
        action="facility_roster",
        subjects=[site, *members],
    )
    lines = [
        f"{len(requests)} requests · {sum(r['minutes'] for r in requests.values())} minutes",
        "Add to rounds leaves the date and provider to the practice.",
        f"Weekly requests · {days}.",
    ]
    sections = [section("Residents", lines, actions if choices else [], choices)]
    if saved:
        sections.append(section("Shared draft", actions=[v.button("Clear shared draft", "clear", context)]))
    if requests:
        pending = [
            f"{members[r['resident']]['label']} · {r.get('day') or 'Any date'} · {r['minutes']} min"
            for r in requests.values()
        ]
        sections.append(section("Awaiting review", sorted(pending)))
    return v.render(v.policy["sites"][site]["label"], sections)


def segment(day, window, confirmed):
    cost = window["outbound"] + window["inbound"] + window["setup"]
    if min(window["outbound"], window["inbound"], window["setup"]) < 0 or cost > window["minutes"]:
        raise ValueError("Travel exceeds shift.")
    return Segment(
        day,
        window["provider"],
        window["minutes"] - cost,
        mode=window["mode"],
        confirmed=confirmed,
        start=window["start"] + window["outbound"] + window["setup"],
    )


def availability(v, site, day, window):
    # The development profile assigns a distinct weekday to each facility.
    start = datetime.combine(day, time(), ZoneInfo(v.zone)) + timedelta(minutes=window["start"])
    if start.timestamp() <= v.db.now:
        return False
    hour, minute = divmod(window["start"], 60)
    booking = dict(
        registry_practice=v.db.practice,
        registry_provider=window["provider"],
        registry_patient=None,
        day=day.isoformat(),
        slot=f"{hour:02d}:{minute:02d}",
        portal_minutes=window["minutes"],
    )
    return bool(
        sessions._clinicians(v.db.practice, selected=window["provider"])
    ) and sessions.capacity_available(frappe.db, booking)


def proposal(v, site, day):
    (window,) = v.policy["sites"][site]["capacity"]
    return fingerprint([site, day.isoformat(), window, current(v, site), v.db.get("counter", "calendar", 0)])


def confirm(v, data):
    v.staff("plan")
    site = data["site"]
    day = date.fromisoformat(data["day"])
    (window,) = v.policy["sites"][site]["capacity"]
    key = [site, day.isoformat()]
    if (
        window["mode"] != "on-demand"
        or day not in dates(v.policy, site)
        or proposal(v, site, day) != data["proposal"]
        or not current(v, site)
        or v.db.get("coverage", key)
        or not availability(v, site, day, window)
    ):
        raise frappe.PermissionError
    v.db.put("coverage", key, dict(window=window, actor=v.user, at=v.db.now))
    v.db.revise()
    v.message = f"Coverage confirmed for {day}. Visits still need practice review."
    return plan(v)


def site_windows(v, site, lines, actions):
    windows = []
    (window,) = v.policy["sites"][site]["capacity"]
    for day in dates(v.policy, site):
        if not availability(v, site, day, window):
            lines.append(f"{day} · No available shift.")
            continue
        saved = v.db.get("coverage", [site, day.isoformat()], {})
        confirmed = window["confirmed"] or saved.get("window") == window
        slot = segment(day, window, confirmed)
        if window["mode"] == "on-demand" and not confirmed:
            lines.append(f"{day} · On demand, awaiting coverage.")
            actions.append(
                v.button(
                    f"Confirm {window['minutes']} min for {v.policy['sites'][site]['label']} · {day}",
                    "cover",
                    dict(site=site, day=day.isoformat(), proposal=proposal(v, site, day)),
                )
            )
            continue
        windows.append(slot)
        lines.append(
            f"{day} · {window['minutes']} min shift · {window['outbound'] + window['inbound']} driving · "
            f"{window['setup']} setup · {slot.minutes} patient minutes"
        )
    return windows


def plan(v):
    v.staff("plan")
    sections = []
    for site, location in v.policy["sites"].items():
        requests = current(v, site)
        if not requests:
            continue
        eligible = active(v.db, v.policy, site)
        planner = GroupSchedule(
            v.db.practice,
            authorize=lambda a, s, r: a == v.user and s == site and r in eligible,
            windows=lambda: (),
        )
        needs = [
            Need(
                item["resident"],
                key,
                item["minutes"],
                day=date.fromisoformat(item["day"]) if item.get("day") else None,
            )
            for key, item in requests.items()
        ]
        planner.add_to_rounds(v.user, site, needs)
        lines = [f"{len(needs)} requests · {sum(n.minutes for n in needs)} minutes"]
        actions = []
        windows = site_windows(v, site, lines, actions)

        def admitted(need, segment, first, last):
            zone = ZoneInfo(v.zone)
            start = sessions._elapsed_start(segment.day, first, zone)
            end = sessions._elapsed_start(segment.day, last, zone)
            member = eligible[need.patient]
            return bool(
                start and end and member["start"] <= start.timestamp() and end.timestamp() <= member["until"]
            )

        result = planner.plan_rounds(v.user, site, windows, eligible=admitted)
        lines += [f"{eligible[n.patient]['label']} · {s.day} · {s.mode}" for n, s in result.assigned]
        lines.append(f"{len(result.pending)} pending")
        lines.append("Preview only. No visit is booked.")
        sections.append(section(location["label"], lines, actions))
    return v.render("Rounds demand", sections or [section("No current requests")])
