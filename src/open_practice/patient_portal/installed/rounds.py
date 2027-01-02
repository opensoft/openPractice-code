"""Roster demand, coverage and reviewable rounds in the isolated practice."""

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
    booked = v.db.get("bookings", site, {})
    today = datetime.fromtimestamp(v.db.now, ZoneInfo(v.zone)).date().isoformat()
    return {
        key: item
        for key, item in v.db.get("needs", site, {}).items()
        if key not in booked
        and item["resident"] in valid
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


def _future_dates(v, site):
    return tuple(day for day in dates(v.policy, site) if interval(v, site, day)[0] > v.db.now)


def _request_key(v, site, ref, member, when):
    return fingerprint([site, ref, member["start"], when or "request", v.policy["week"]])


def _occupied_requests(v, requests, booked):
    # Retain the original request as history. Its assigned date stays occupied.
    # After an undated visit ends, allow a new request for the same admission.
    occupied = {(r["resident"], r["admission"], r["day"]) for r in booked.values()}
    for key, row in requests.items():
        visit = booked.get(key)
        if visit and not row.get("day"):
            start = sessions._elapsed_start(
                date.fromisoformat(visit["day"]), sessions._minute(visit["slot"]), ZoneInfo(v.zone)
            )
            if start and start.timestamp() + visit["minutes"] * 60 <= v.db.now:
                continue
        occupied.add((row["resident"], row["admission"], row.get("day")))
    return occupied


def add_requests(v, site, members, command):
    if not v.selections:
        raise frappe.PermissionError
    standing = command == "standing"
    days = _future_dates(v, site) if standing else (None,)
    if not days:
        v.message = "No future weekly shifts remain. Your draft is unchanged."
        return False
    requests = v.db.get("needs", site, {})
    selected = set(v.selections)
    for prior in current(v, site).values():
        if prior["resident"] not in selected:
            continue
        if (standing and not prior.get("day")) or (not standing and prior.get("day")):
            v.message = "A selected resident already has a different request. No requests were added."
            return False
    # A resident may already have one or two of the weekly dates. Preserve
    # each original estimate and fill only missing occurrences for this admission.
    booked = v.db.get("bookings", site, {})
    occupied = _occupied_requests(v, requests, booked)
    before = len(requests)
    for ref in v.selections:
        member = members[ref]
        for day in days:
            when = day.isoformat() if day else None
            if (ref, member["start"], when) in occupied:
                continue
            if day and not request_allowed(v, site, day, member, member["minutes"]):
                raise frappe.PermissionError
            key = _request_key(v, site, ref, member, when)
            if key in booked:
                # A follow-up must never replace a fulfilled occurrence or its receipt.
                key = fingerprint([key, sorted(booked)])
            if key in requests or key in booked:
                raise frappe.PermissionError
            requests[key] = dict(
                resident=ref,
                admission=member["start"],
                minutes=member["minutes"],
                day=when,
                submitted=v.db.now,
                by=v.user,
            )
    if len(requests) != before:
        v.db.put("needs", site, requests)
        v.db.revise()
    added = len(requests) - before
    noun = "request" if added == 1 else "requests"
    v.message = f"{added} new {noun}. Practice review is required. No time is reserved."
    return True


def _roster(v, site):
    if (
        site not in v.policy["sites"]
        or min(v.account["expires"], v.account["sites"].get(site, 0)) <= v.db.now
    ):
        raise frappe.PermissionError
    return active(v.db, v.policy, site)


def _audit_roster(v, site, members):
    viewer = audit.PortalViewer(v.db.practice, v.policy["office"], fingerprint([v.user, site]), "membership")
    audit.record_portal_response(
        viewer,
        practice_id=v.db.practice,
        office_id=v.policy["office"],
        action="facility_roster",
        subjects=[site, *members],
    )


def facility(v, command, data):
    site = data["site"] if isinstance(data, dict) else data
    members = _roster(v, site)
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
        if command == "standing":
            available = [day.isoformat() for day in _future_dates(v, site)]
            if not available or data.get("dates") != available:
                v.message = (
                    "Weekly dates changed. Review the remaining shifts."
                    if available
                    else "No future weekly shifts remain."
                ) + " Your draft is unchanged."
                return facility(v, "site", site)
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
    future = _future_dates(v, site)
    days = ", ".join(f"{d:%a %b %d}" for d in future)
    weekly = {1: "Request remaining week", 2: "Request two weekly rounds", 3: "Request three weekly rounds"}
    actions = [
        v.button(label, op, context, options=options)
        for label, op in (
            ("Save for next shift", "draft"),
            ("Add to rounds", "request"),
        )
    ]
    if future:
        series = dict(context, dates=[day.isoformat() for day in future])
        actions.append(v.button(weekly[len(future)], "standing", series, options=options))
    _audit_roster(v, site, members)
    lines = [
        f"{len(requests)} requests · {sum(r['minutes'] for r in requests.values())} minutes",
        "Add to rounds leaves the date and provider to the practice.",
        f"Weekly requests · {days}." if future else "No future weekly shifts remain.",
    ]
    sections = [section("Residents", lines, actions if choices else [], choices)]
    if saved:
        sections.append(section("Shared draft", actions=[v.button("Clear shared draft", "clear", context)]))
    if requests:
        pending = [
            f"{members[r['resident']]['label']} · {r.get('day') or 'Any date'} · {r['minutes']} min"
            for r in requests.values()
        ]
        review = [
            v.button("Review dates for " + members[ref]["label"], "resident_dates", dict(site=site, ref=ref))
            for ref in sorted({r["resident"] for r in requests.values()})
        ]
        sections.append(section("Awaiting review", sorted(pending), review))
    if requests and site in v.account.get("book_sites", ()):
        from . import fixed

        fixed.append_options(v, site, members, sections)
    if v.db.get("bookings", site, {}):
        from . import confirmations

        confirmations.append_visits(v, site, members, sections)
    return v.render(v.policy["sites"][site]["label"], sections)


def _date_options(v, site, member, rows, occupied):
    """A move preserves submitted minutes. An additional request uses today's estimate."""
    options = {}
    for day in dates(v.policy, site):
        when = day.isoformat()
        if when in occupied or interval(v, site, day)[0] <= v.db.now:
            continue
        for key, row in rows.items():
            old = row.get("day")
            if old and interval(v, site, date.fromisoformat(old))[0] <= v.db.now:
                continue
            if request_allowed(v, site, day, member, row["minutes"]):
                label = f"Move {old} to {when}" if old else f"Choose date · {when}"
                options[label] = (key, when, row["minutes"])
        if None not in occupied and request_allowed(v, site, day, member, member["minutes"]):
            options[f"Add date · {when}"] = (None, when, member["minutes"])
    return options


def _save_date(v, site, ref, member, change):
    source, when, minutes = change
    requests = v.db.get("needs", site, {})
    key = _request_key(v, site, ref, member, when)
    if key in requests:
        raise frappe.PermissionError
    prior = requests.pop(source) if source else None
    updated = dict(
        resident=ref,
        admission=member["start"],
        day=when,
        minutes=minutes,
        submitted=v.db.now,
        by=v.user,
        revision=fingerprint(v.key),
    )
    requests[key] = updated
    v.db.put("request_change", v.key, dict(site=site, before=prior, after=updated))
    v.db.put("needs", site, requests)
    v.db.revise()
    v.message = f"Requested {when} for {member['label']}. No time is reserved."


def _date_choices(v, site, ref, member, rows):
    # An occupied date still blocks duplicates even if the submitting shift cannot see it.
    existing = {k: r for k, r in current(v, site).items() if r["resident"] == ref}
    occupied = {r.get("day") for r in existing.values()}
    occupied.update(
        r["day"]
        for r in v.db.get("bookings", site, {}).values()
        if r["resident"] == ref and r["admission"] == member["start"]
    )
    options = _date_options(v, site, member, rows, occupied)
    revision = fingerprint([member, existing, rows])
    return options, revision


def request_change(v, command, data):
    """Rebuild the choices under the practice lock for each review and confirmation."""
    site, ref = data["site"], data["ref"]
    members = _roster(v, site)
    rows = {k: r for k, r in visible_requests(v, site, members).items() if r["resident"] == ref}
    if not rows:
        raise frappe.PermissionError
    member = members[ref]
    options, revision = _date_choices(v, site, ref, member, rows)
    actions = [v.button("Keep current requests", "site", site)]
    lines = sorted(f"{r.get('day') or 'Any date'} · {r['minutes']} min" for r in rows.values())
    if command == "resident_dates":
        for label in options:
            context = dict(site=site, ref=ref, revision=revision, label=label)
            actions.append(v.button(label, "resident_review", context))
        if not options:
            lines.append("No other dates available.")
    else:
        label = data.get("label")
        if data.get("revision") != revision or label not in options:
            raise frappe.PermissionError
        if command == "resident_confirm":
            _save_date(v, site, ref, member, options[label])
            return facility(v, "site", site)
        if command != "resident_review":
            raise frappe.PermissionError
        lines.append(f"{label} · {options[label][2]} min. Practice review is required. No time is reserved.")
        actions.append(v.button("Confirm request date", "resident_confirm", data))
    _audit_roster(v, site, [ref])
    heading = v.policy["sites"][site]["label"] + " · " + member["label"]
    return v.render("Review request dates", [section(heading, lines, actions)])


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


def availability(v, day, window, *, snapshot=None):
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
    ) and sessions.capacity_available(frappe.db, booking, zone=v.zone, snapshot=snapshot)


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
        or not availability(v, day, window)
    ):
        raise frappe.PermissionError
    v.db.put("coverage", key, dict(window=window, actor=v.user, at=v.db.now))
    v.db.revise()
    v.message = f"Coverage confirmed for {day}. Visits still need practice review."
    return plan(v)


def _team_capacity(v, site, window, lines, snapshot):
    """One concurrent patient segment per available clinician. Travel is per person."""
    from . import booking

    windows, state = [], []
    for day in dates(v.policy, site):
        providers = booking.team_windows(v, site, day, window, snapshot=snapshot)
        state.append([day.isoformat(), providers])
        if not providers:
            lines.append(f"{day} · No available shift.")
            continue
        slots = [segment(day, {**window, "provider": provider}, True) for provider in providers]
        windows.extend(slots)
        travel = window["outbound"] + window["inbound"]
        lines.append(
            f"{day} · {len(providers)} eligible · {sum(s.minutes for s in slots)} patient minutes total"
        )
        lines.append(
            f"Each clinician · {window['minutes']} min shift · {travel} driving · "
            f"{window['setup']} setup · {window['minutes'] - travel - window['setup']} patient minutes"
        )
    return windows, [], state


def _offer_coverage(v, site, day, window, saved, lines, actions):
    """Offer individual coverage and indicate whether the Friday planner may use it."""
    if saved is not None:
        lines.append(f"{day} · Coverage changed. Review the shift.")
        return False
    lines.append(f"{day} · On demand, awaiting coverage.")
    if actions is not None:
        label = f"Confirm {window['minutes']} min for {v.policy['sites'][site]['label']} · {day}"
        data = {"site": site, "day": day.isoformat(), "proposal": proposal(v, site, day)}
        actions.append(v.button(label, "cover", data))
    return day.weekday() == 4


def site_windows(v, site, lines, actions, *, snapshot=None):
    facility = v.policy["sites"][site]
    (window,) = facility["capacity"]
    if facility.get("additional_providers"):
        if window["mode"] != "fixed" or not window["confirmed"]:
            return [], [], []
        return _team_capacity(v, site, window, lines, snapshot if snapshot is not None else {})
    return _single_capacity(v, site, window, lines, actions, snapshot)


def _single_capacity(v, site, window, lines, actions, snapshot):
    windows, optional, state = [], [], []
    for day in dates(v.policy, site):
        saved = v.db.get("coverage", [site, day.isoformat()])
        available = availability(v, day, window, snapshot=snapshot)
        state.append([day.isoformat(), available, saved])
        if not available:
            lines.append(f"{day} · No available shift.")
            continue
        confirmed = window["confirmed"] or (saved or {}).get("window") == window
        if window["mode"] == "on-demand" and not confirmed:
            if _offer_coverage(v, site, day, window, saved, lines, actions):
                optional.append(segment(day, window, True))
            continue
        slot = segment(day, window, confirmed)
        windows.append(slot)
        lines.append(shift_line(day, window, slot.minutes))
    return windows, optional, state


def shift_line(day, window, usable):
    return (
        f"{day} · {window['minutes']} min shift · {window['outbound'] + window['inbound']} driving · "
        f"{window['setup']} setup · {usable} patient minutes"
    )


def useful_fridays(allocate, windows, optional, baseline):
    """Compare at most seven subsets of the three Fridays. Never displace a fitting visit."""
    from itertools import combinations

    best, extra = baseline, ()
    for count in range(1, len(optional) + 1):
        for shifts in combinations(optional, count):
            result = allocate([*windows, *shifts])
            if len(result.pending) < len(best.pending) and set(result.pending) < set(baseline.pending):
                best, extra = result, shifts
    return extra, best


def site_plan(v, site, requests, lines, actions, *, preview=None):
    members = active(v.db, v.policy, site)
    planner = GroupSchedule(
        v.db.practice,
        authorize=lambda a, s, r: a == v.user and s == site and r in members,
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
    demand = _demand(requests)
    lines.insert(0, demand)
    windows, optional, state = preview if preview is not None else site_windows(v, site, lines, actions)
    zone = ZoneInfo(v.zone)

    def admitted(need, slot, first, last):
        start = sessions._elapsed_start(slot.day, first, zone)
        end = sessions._elapsed_start(slot.day, last, zone)
        member = members[need.patient]
        return bool(
            start and end and member["start"] <= start.timestamp() and end.timestamp() <= member["until"]
        )

    def allocate(slots):
        return planner.plan_rounds(v.user, site, slots, eligible=admitted)

    baseline = allocate(windows)
    lines += [f"{members[n.patient]['label']} · {s.day} · {s.mode}" for n, s in baseline.assigned]
    lines.append(f"{len(baseline.pending)} pending")
    lines.append("Preview only. No visit is booked.")
    if not baseline.pending or not optional:
        return None, []
    shifts, result = useful_fridays(allocate, windows, optional, baseline)
    if not shifts:
        return None, []
    (window,) = v.policy["sites"][site]["capacity"]
    days = [s.day.isoformat() for s in shifts]
    revision = v.db.get("counter", "calendar", 0)
    assigned = [(n.reference, s.day.isoformat()) for n, s in result.assigned]
    signature = fingerprint(
        [v.db.practice, v.user, v.zone, site, window, members, requests, state, revision, assigned]
    )
    hour, minute = divmod(window["start"], 60)
    details = [
        demand,
        f"{len(baseline.pending)} pending now · {len(result.pending)} pending after confirmation",
        f"Each shift starts at {hour:02d}:{minute:02d} · {v.zone}",
    ]
    for shift in shifts:
        visits = [n for n, s in result.assigned if s == shift]
        details.append(shift_line(shift.day, window, shift.minutes))
        details.append(f"{len(visits)} visits fit · {sum(n.minutes for n in visits)} patient minutes needed")
    details.append("Confirm coverage only. Visits still need practice review.")
    return dict(site=site, days=days, proposal=signature), details


def team(v, command, data):
    """Review or accept one complete set of site shifts under the portal's practice lock."""
    v.staff("plan")
    site = data["site"]
    if site not in v.policy["sites"] or command not in ("team_review", "team_confirm"):
        raise frappe.PermissionError
    location = v.policy["sites"][site]
    label = location["label"]
    expected, lines = site_plan(v, site, current(v, site), [], None)
    if not expected or data != expected:
        raise frappe.PermissionError
    if command == "team_review":
        actions = [
            v.button("Keep current coverage", "plan"),
            v.button(f"Confirm Friday coverage · {label}", "team_confirm", expected),
        ]
        return v.render("Review Friday coverage", [section(label, lines, actions)])

    # No writes until every date has been revalidated. The request owns the commit.
    (window,) = location["capacity"]
    saved = dict(window=window, actor=v.user, at=v.db.now)
    for day in expected["days"]:
        v.db.put("coverage", [site, day], saved)
    if any(v.db.get("coverage", [site, day]) != saved for day in expected["days"]):
        raise frappe.PermissionError
    v.db.revise()
    v.message = f"Friday coverage confirmed for {label}. No visits were booked."
    return plan(v)


def _demand(requests):
    noun = "request" if len(requests) == 1 else "requests"
    return f"{len(requests)} {noun} · {sum(row['minutes'] for row in requests.values())} minutes"


def _linked_plan(v, site, requests, lines, actions, preview, snapshot):
    from . import booking

    result = booking.offer(v, site, requests, actions, preview=preview, snapshot=snapshot)
    lines.insert(0, _demand(requests))
    if result:
        lines.extend(result[1])
        lines.append("Preview only. No visit is booked.")
    else:
        lines.append(f"{len(requests)} pending. Check coverage, agreement and resident availability.")


def plan(v):
    v.staff("plan")
    sections = []
    for site, location in v.policy["sites"].items():
        requests = current(v, site)
        if not requests:
            continue
        lines, actions = [], []
        snapshot = {}
        preview = site_windows(v, site, lines, actions, snapshot=snapshot)
        (window,) = location["capacity"]
        if location.get("location") and window["mode"] == "fixed":
            _linked_plan(v, site, requests, lines, actions, preview, snapshot)
        else:
            option, _ = site_plan(v, site, requests, lines, actions, preview=preview)
            if option:
                actions.append(
                    v.button(f"Review Friday coverage · {location['label']}", "team_review", option)
                )
            if location.get("location"):
                from . import booking

                booking.offer(v, site, requests, actions, preview=preview, snapshot=snapshot)
        sections.append(section(location["label"], lines, actions))
    return v.render("Rounds demand", sections or [section("No current requests")])
