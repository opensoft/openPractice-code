"""Independent registration decisions and all-or-none Session Desk reservations."""

from datetime import datetime, timedelta
from uuid import uuid4
from zoneinfo import ZoneInfo

import frappe

from ... import frappe_session_desk as desk
from ...registry import audit, lifecycle, sessions
from ...registry.api import v1
from .api import section
from .store import fingerprint


def people(view, operation):
    records = view.db.get("grant", view.user, {})
    return {
        ref: row
        for ref, row in records.items()
        if row["expires"] > view.db.now
        and operation in row["rights"]
        and lifecycle.allows_activity(
            view.db.practice, row["patient"], view.policy["day"], office=view.policy["office"]
        )
    }


def intake(v, command, data):
    forms = v.account["forms"]
    queue = v.db.get("intake", "pending", {})
    approved = v.db.get("grant", v.user, {})
    waiting = {r["ref"] for r in queue.values() if r["owner"] == v.user}
    available = {
        k: form
        for k, form in forms.items()
        if k not in waiting and k not in approved and form["until"] > v.db.now
    }
    if command == "submit":
        if not v.selections or not set(v.selections) <= available.keys():
            raise frappe.PermissionError
        for ref in v.selections:
            queue[uuid4().hex] = dict(owner=v.user, ref=ref, form=available[ref], submitted=v.db.now)
        v.db.put("intake", "pending", queue)
        v.message = "Submitted for independent review. Registration does not grant access."
        return home(v)
    options, choices = v.select((ref, item["label"]) for ref, item in available.items())
    actions = [v.button("Register selected", "submit", options=options)] if choices else []
    return v.render(
        "Add Login",
        [
            section(
                "Confirm household details",
                ["Review each registration separately.", f"{len(waiting)} awaiting review."],
                actions,
                choices,
            )
        ],
    )


def decisions(v, command, data):
    v.staff("review")
    queue = v.db.get("intake", "pending", {})
    if command == "approve":
        ticket = queue.get(data)
        if (
            not ticket
            or ticket["owner"] == v.user
            or not frappe.db.get_value("User", ticket["owner"], "enabled", for_update=True)
        ):
            raise frappe.PermissionError
        account = v.db.get("account", ticket["owner"])
        ref, form = ticket["ref"], ticket["form"]
        if (
            not account
            or account["expires"] <= v.db.now
            or account["forms"].get(ref) != form
            or not form.get("evidence")
            or form["until"] <= v.db.now
        ):
            raise frappe.PermissionError
        query = dict(practice_id=v.db.practice, legal_name={"single": form["name"]}, birth_date=form["dob"])
        lookup = v1._search(query, v.db.practice, uuid4().hex)
        if lookup["items"]:
            v.message = "Further identity review required."
        else:
            request = dict(
                **query,
                office_id=v.policy["office"],
                administrative_sex="unknown",
                registration_mode="new_party",
                match_check=lookup["match_check"],
            )
            registered = v1._register(request, v.db.practice, uuid4().hex)
            grants = v.db.get("grant", ticket["owner"], {})
            grants[ref] = dict(
                patient=registered["patient_id"],
                expires=form["until"],
                evidence=form["evidence"],
                reviewer=v.user,
                rights=form["rights"],
                label=form["label"],
                minutes=form["minutes"],
            )
            v.db.put("grant", ticket["owner"], grants)
            v.db.put("decision", data, dict(**ticket, reviewer=v.user, reviewed=v.db.now))
            del queue[data]
            v.db.put("intake", "pending", queue)
            v.message = "Registration approved."
    sections = []
    for key, ticket in queue.items():
        if ticket["owner"] == v.user:
            continue
        item = ticket["form"]
        sections.append(
            section(
                item["label"],
                [item["name"], item["dob"], item["relationship"], item["evidence"]],
                [v.button("Approve " + item["label"], "approve", key)],
            )
        )
    return v.render("Registration review", sections or [section("No pending registrations")])


def home(v):
    grants = people(v, "view")
    actions = [v.button("Add Login", "intake")] if v.account["forms"] else []
    if people(v, "schedule"):
        actions.append(v.button("Schedule family", "family"))
    sections = []
    if actions or grants:
        sections.append(section("Family", [row["label"] for row in grants.values()], actions))
    sites = [
        v.button(v.policy["sites"][s]["label"], "site", s)
        for s, until in v.account["sites"].items()
        if until > v.db.now and s in v.policy["sites"]
    ]
    if sites:
        sections.append(section("Facility rosters", actions=sites))
    tasks = [
        v.button(label, op)
        for grant, label, op in (
            ("review", "Review registrations", "review"),
            ("plan", "Plan rounds", "plan"),
        )
        if grant in v.account["staff"]
    ]
    if tasks:
        sections.append(section("Practice", actions=tasks))
    appointments = []
    for row in people(v, "visits").values():
        visible = False
        for booking in v.db.get("visits", row["patient"], []):
            appt = frappe.db.get_value(
                desk.APPOINTMENT,
                {
                    "name": booking["name"],
                    "registry_practice": v.db.practice,
                    "registry_patient": row["patient"],
                    "registry_office": v.policy["office"],
                },
                ("stage", "day", "slot"),
                as_dict=True,
                for_update=True,
            )
            if appt and appt.stage == "scheduled":
                visible = True
                appointments.append(
                    f"{row['label']} · {appt.day} {appt.slot} · {booking['minutes']} min · {appt.stage}"
                )
        if visible:
            viewer = audit.PortalViewer(
                v.db.practice, v.policy["office"], fingerprint([v.user, row["evidence"]]), "activation"
            )
            audit.record_portal_response(
                viewer,
                practice_id=v.db.practice,
                office_id=v.policy["office"],
                action="calendar",
                subjects=[row["patient"]],
            )
    if appointments:
        sections.append(section("Confirmed appointments", appointments))
    if v.account["forms"] and not grants:
        sections[0]["lines"].append("Choose Add Login to submit household registrations for review.")
    return v.render("My Accounts", sections)


def clock(minute):
    return f"{minute // 60:02d}:{minute % 60:02d}"


def terms(v, refs):
    grants = people(v, "schedule")
    if not refs or len(set(refs)) != len(refs) or not set(refs) <= grants.keys():
        raise frappe.PermissionError
    return [
        (grants[ref]["patient"], grants[ref]["minutes"], grants[ref]["evidence"], grants[ref]["expires"])
        for ref in refs
    ]


def candidate(v, visits):
    p = v.policy
    office = p["office"]
    if (
        not sessions.shared_schedule(v.db.practice)
        or not desk.enabled()
        or not sessions._clinicians(v.db.practice, selected=p["provider"])
        or not sessions._location_rows(office, selected=p["clinic"])
    ):
        return None
    # Search once per contiguous block. Revalidate the same reviewed block on confirmation.
    if any(type(minutes) is not int or not 15 <= minutes <= 60 for _, minutes, _, _ in visits):
        return None
    total = sum(minutes for _, minutes, _, _ in visits)
    snapshot = {}
    for start in range(p["start"], min(p["end"], 1440) - total + 1, 5):
        items = block(v, visits, start, snapshot)
        if items:
            return items
    return None


def block(v, visits, cursor, snapshot):
    p = v.policy
    office = p["office"]
    items = []
    day = datetime.fromisoformat(p["day"]).date()
    zone = ZoneInfo(v.zone)
    for patient, minutes, _, expires in visits:
        start = sessions._elapsed_start(day, cursor, zone)
        end = sessions._elapsed_start(day, cursor + minutes, zone)
        if (
            not start
            or not end
            or start.timestamp() <= v.db.now
            or end.timestamp() > min(expires, v.account["expires"])
            or end - start != timedelta(minutes=minutes)
        ):
            return None
        item = dict(
            registry_practice=v.db.practice,
            registry_office=office,
            registry_patient=patient,
            registry_provider=p["provider"],
            location=p["clinic"],
            mode="in-person",
            day=p["day"],
            slot=clock(cursor),
            roster="[]",
            visit_type=desk.STANDARD_VISIT,
        )
        if not sessions.capacity_available(
            frappe.db, {**item, "portal_minutes": minutes}, zone=v.zone, snapshot=snapshot
        ):
            return None
        items.append(item)
        cursor += minutes
    return items


def schedule(v, command, data):
    grants = people(v, "schedule")
    if not grants:
        raise frappe.PermissionError
    if command == "family":
        options, choices = v.select(
            (ref, g["label"] + " · " + str(g["minutes"]) + " min") for ref, g in grants.items()
        )
        return v.render(
            "Schedule family",
            [
                section(
                    "Select patients",
                    actions=[v.button("Find appointments", "find", options=options)],
                    choices=choices,
                )
            ],
        )
    refs = v.selections if command == "find" else data["refs"]
    visits = terms(v, refs)
    items = candidate(v, visits)
    signature = fingerprint([v.zone, items, visits])
    if not items or (command == "confirm" and signature != data["signature"]):
        v.message = "That block is unavailable. No appointments were added."
        return home(v)
    if command == "find":
        lines = [
            f"{item['slot']} · {grants[ref]['label']} · {grants[ref]['minutes']} min"
            for item, ref in zip(items, refs)
        ]
        lines.append(f"Same clinician · {v.zone}. No time is reserved until confirmation.")
        return v.render(
            "Consecutive appointments",
            [
                section(
                    v.policy["day"],
                    lines,
                    [v.button("Confirm appointments", "confirm", dict(refs=refs, signature=signature))],
                )
            ],
        )
    if len({patient for patient, *_ in visits}) != len(visits):
        raise frappe.PermissionError
    for item, (patient, minutes, evidence, _) in zip(items, visits):
        reference = "group-" + uuid4().hex
        if desk.save_session_booking(reference, item) != reference:
            raise frappe.PermissionError
        v.db.put("duration", reference, minutes)
        prior = v.db.get("visits", patient, [])
        v.db.put("visits", patient, prior + [dict(name=reference, minutes=minutes)])
        viewer = audit.PortalViewer(
            v.db.practice, v.policy["office"], fingerprint([v.user, evidence]), "activation"
        )
        audit.record_event(
            viewer,
            action="book_session",
            request_id=uuid4().hex,
            subjects=[patient, reference],
            after=dict(minutes=minutes, day=item["day"], slot=item["slot"]),
        )
    v.db.revise()
    v.message = f"{len(items)} appointments confirmed together."
    return home(v)
