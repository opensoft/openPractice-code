"""Immutable dated coverage and its local transactional change events."""

from collections import defaultdict
from datetime import date, timedelta
import json
import unicodedata
from uuid import uuid4

from . import same_person
from .transport import ApiFault, closed_fields, opaque_id


VERSION = "Registry Coverage Version"
EVENT = "Registry Coverage Event"
PRIORITIES = ("primary", "secondary", "tertiary")
ACTIONS = {"create", "revise", "deactivate", "reactivate"}
REQUIRED = {"payer_party_id", "member_id", "priority", "subscriber", "relationship"}
VERSION_FIELDS = (
    "name", "fact_id", "ordinal", "effective_on", "effective_through", "active", "values_json",
)


def _date(value):
    if not isinstance(value, str):
        raise ApiFault(400, "invalid_request")
    try:
        parsed = date.fromisoformat(value)
    except ValueError:
        raise ApiFault(400, "invalid_request") from None
    if parsed.isoformat() != value or parsed.year < 1000:
        raise ApiFault(400, "invalid_request")
    return value


def _identifier(value):
    if (
        not isinstance(value, str)
        or not value.strip()
        or len(value) > 140
        or any(unicodedata.category(char) in {"Cc", "Cs"} for char in value)
    ):
        raise ApiFault(400, "invalid_request")
    return value.strip()


def _organizations(practice):
    return {"practice": practice, "kind": "organization"}


def payer_organizations(practice, payer_ids=None):
    """Project organization names for scoped registry coverage, without party demographics."""
    import frappe

    if payer_ids is not None and not payer_ids:
        return []
    filters = _organizations(practice)
    if payer_ids is not None:
        filters["name"] = ["in", sorted(payer_ids)]
    rows = frappe.get_all(
        "Registry Party", filters=filters, fields=["name", "legal_name_json"]
    )
    choices = []
    for row in rows:
        try:
            legal_name = json.loads(row.legal_name_json)
        except (TypeError, ValueError):
            continue
        label = legal_name.get("single") if isinstance(legal_name, dict) else None
        if isinstance(label, str) and label.strip():
            choices.append({"id": row.name, "name": label})
    return sorted(choices, key=lambda option: (option["name"].casefold(), option["id"]))


def _verify_payer(patient, payer):
    import frappe

    actual = frappe.db.get_value(
        "Registry Party",
        {"name": payer, **_organizations(patient["practice_id"])},
        "name",
        for_update=True,
    )
    if actual != payer:
        raise ApiFault(404, "not_found")


def _subscriber(patient, values, previous, actor, tokens):
    subscriber = values["subscriber"]
    relationship = values["relationship"]
    if subscriber == "self" and relationship == "self":
        return subscriber, patient["party_id"]
    if not isinstance(subscriber, dict) or relationship not in ("spouse", "child", "other"):
        raise ApiFault(400, "invalid_request")
    if subscriber == {"retain": True} and subscriber.get("retain") is True:
        if (not previous or not isinstance(previous["subscriber"], dict)
                or relationship != previous["relationship"] or actor is None):
            raise ApiFault(409, "action_held")
        return previous["subscriber"], previous["subscriber_party_id"]
    # Legacy clients supplied an unverified party ID by itself. Keep that request held.
    if set(subscriber) == {"party_id"}:
        opaque_id(subscriber["party_id"])
        raise ApiFault(409, "action_held")
    from . import subscribers

    return subscribers.resolve(patient, actor, tokens, relationship, subscriber)


def _values(patient, values, *, previous=None, actor=None, tokens=None):
    closed_fields(values, REQUIRED, {"group_number"})
    if values["priority"] not in PRIORITIES:
        raise ApiFault(400, "invalid_request")

    payer = opaque_id(values["payer_party_id"])
    member = _identifier(values["member_id"])
    group = values.get("group_number")
    if group is not None:
        group = _identifier(group)
    _verify_payer(patient, payer)
    subscriber, party = _subscriber(patient, values, previous, actor, tokens)
    return {
        "payer_party_id": payer, "member_id": member, "group_number": group,
        "priority": values["priority"], "subscriber": subscriber,
        "subscriber_party_id": party, "relationship": values["relationship"],
    }


def _timelines(patient):
    import frappe

    rows = frappe.db.get_values(
        VERSION,
        {"practice": patient["practice_id"], "patient": patient["patient_id"]},
        list(VERSION_FIELDS),
        for_update=True,
        order_by="fact_id asc, ordinal asc",
        as_dict=True,
    )
    timelines = defaultdict(list)
    for raw in rows:
        row = {
            **raw,
            "effective_on": str(raw["effective_on"]),
            "effective_through": str(raw["effective_through"]) if raw["effective_through"] else None,
        }
        timelines[row["fact_id"]].append(row)
    return timelines


def _view(row, successor=None, *, history=False):
    start, recorded_end = row["effective_on"], row["effective_through"]
    end = recorded_end
    superseded = False
    if successor is not None:
        successor_start = successor["effective_on"]
        superseded = successor_start == start
        if not superseded:
            last_day = (date.fromisoformat(successor_start) - timedelta(days=1)).isoformat()
            if end is None or last_day < end:
                end = last_day

    result = {
        "fact_id": row["fact_id"],
        "version_id": row["name"],
        "effective_on": start,
        "effective_through": end,
        "active": bool(row["active"]),
        "values": json.loads(row["values_json"]),
    }
    if history:
        result["superseded"] = superseded
        result["recorded_effective_through"] = recorded_end
    return result


def _versions(timelines):
    for lineage in timelines.values():
        for index, row in enumerate(lineage):
            successor = lineage[index + 1] if index + 1 < len(lineage) else None
            yield _view(row, successor, history=True)


def _contains(day, start, through):
    return start <= day and (through is None or day <= through)


def _in_force(version, day):
    return (
        version["active"] and not version["superseded"]
        and _contains(day, version["effective_on"], version["effective_through"])
    )


def claim_versions(patient, service_dates, *, payer, member):
    """Resolve only immutable version IDs under the same lock as the scoped patient read."""
    versions = list(_versions(_timelines(patient)))
    selected = {}
    if not versions and payer is None:
        # Only roster-only fixtures without any registry history can omit this link.
        return selected
    for day in sorted({str(value) for value in service_dates}):
        primary = [
            row for row in versions
            if _in_force(row, day) and row["values"]["priority"] == "primary"
        ]
        if len(primary) != 1:
            raise ValueError("Verify exactly one primary registry coverage for the service date.")
        values = primary[0]["values"]
        if not payer or values["payer_party_id"] != payer:
            raise ValueError("The primary coverage must match the configured Novitas payer.")
        if (values["subscriber"] != "self" or values["relationship"] != "self"
                or values["subscriber_party_id"] != patient["party_id"]):
            raise ValueError("The primary coverage subscriber must be the registry patient.")
        if values["member_id"] != member:
            raise ValueError("The primary member identifier must match the approved synthetic roster.")
        selected[day] = primary[0]["version_id"]
    return selected


def project(patient, *, as_of, include_history=False):
    """Return dated active coverage or the authorized immutable version history."""
    day = _date(as_of)
    versions = _versions(_timelines(patient))
    if include_history:
        return sorted(versions, key=lambda version: version["effective_on"])
    current = []
    for version in versions:
        if _in_force(version, day):
            current.append({
                key: value for key, value in version.items()
                if key not in {"superseded", "recorded_effective_through"}
            })
    return sorted(current, key=lambda version: PRIORITIES.index(version["values"]["priority"]))


def _transition(patient, action, start, through, values, previous, actor, tokens, *, reviewed_self):
    if action == "create":
        return True, through, _values(patient, values, actor=actor, tokens=tokens)

    existing = json.loads(previous["values_json"])
    if reviewed_self and existing["subscriber"] != "self":
        raise ApiFault(409, "action_held")
    if (not reviewed_self and actor is not None
            and existing["subscriber_party_id"] in same_person.protected_members(patient["practice_id"], actor.party_id)):
        raise ApiFault(409, "action_held")
    previous_start, previous_end = previous["effective_on"], previous["effective_through"]
    if start < previous_start:
        raise ApiFault(409, "action_held")
    currently_effective = bool(previous["active"]) and _contains(start, previous_start, previous_end)
    if action == "revise":
        if not currently_effective:
            raise ApiFault(409, "action_held")
        # Omitting the end of a correction preserves the last scheduled end.
        end = through if through is not None else previous_end
        return True, end, _values(patient, values, previous=existing, actor=actor, tokens=tokens)

    if action == "deactivate":
        if values is not None or through is not None:
            raise ApiFault(400, "invalid_request")
        if not currently_effective:
            raise ApiFault(409, "action_held")
        return False, None, existing

    if currently_effective:
        raise ApiFault(409, "action_held")
    if existing["subscriber"] == "self":
        if values is not None:
            raise ApiFault(400, "invalid_request")
    else:
        if values is None:
            raise ApiFault(409, "action_held")
        closed_fields(values, {"subscriber"})
        subscriber = values["subscriber"]
        if not isinstance(subscriber, dict) or subscriber.get("party_id") != existing["subscriber_party_id"]:
            raise ApiFault(409, "action_held")
        snapshot, _ = _subscriber(
            patient, {"subscriber": subscriber, "relationship": existing["relationship"]}, None, actor, tokens,
        )
        existing["subscriber"] = snapshot
    _verify_payer(patient, existing["payer_party_id"])
    return True, through, existing


def _check_priority(timelines, fact_id, start, through, priority):
    for candidate in _versions(timelines):
        candidate_end = candidate["effective_through"]
        if (
            candidate["fact_id"] != fact_id
            and candidate["active"]
            and not candidate["superseded"]
            and candidate["values"]["priority"] == priority
            and (candidate_end is None or start <= candidate_end)
            and (through is None or candidate["effective_on"] <= through)
        ):
            raise ApiFault(409, "coverage_overlap", conflict_fact_id=candidate["fact_id"])


def _scope(patient):
    return {"practice": patient["practice_id"], "patient": patient["patient_id"]}


def _write_event(patient, row, predecessor):
    import frappe

    start = row["effective_on"]
    through = row["effective_through"]
    if predecessor and predecessor["active"] and _contains(
        start, predecessor["effective_on"], predecessor["effective_through"]
    ):
        old_end = predecessor["effective_through"]
        if row["active"]:
            through = None if old_end is None or through is None else max(old_end, through)
        else:
            through = old_end
    frappe.get_doc({
        "doctype": EVENT, **_scope(patient), "kind": "coverage_changed",
        "coverage_fact_id": row["fact_id"], "version_id": row["name"],
        "affected_from": start, "affected_through": through,
    }).insert(ignore_permissions=True, set_name=uuid4().hex)


def _plan_change(patient, *, action, effective_on, effective_through, fact_id, values, actor, tokens, reviewed_self):
    if reviewed_self and values is not None and (
        values.get("subscriber") != "self" or values.get("relationship") != "self"
    ):
        raise ApiFault(409, "action_held")

    if not isinstance(action, str) or action not in ACTIONS:
        raise ApiFault(400, "invalid_request")
    start = _date(effective_on)
    through = _date(effective_through) if effective_through is not None else None
    if through is not None and start > through:
        raise ApiFault(400, "invalid_request")

    timelines = _timelines(patient)
    if action == "create":
        if fact_id is not None:
            raise ApiFault(400, "invalid_request")
        fact_id, previous = uuid4().hex, None
    else:
        fact_id = opaque_id(fact_id)
        lineage = timelines.get(fact_id)
        if not lineage:
            raise ApiFault(404, "not_found")
        previous = lineage[-1]

    active, through, data = _transition(
        patient, action, start, through, values, previous, actor, tokens, reviewed_self=reviewed_self,
    )
    if active:
        _check_priority(timelines, fact_id, start, through, data["priority"])

    record = {
        "fact_id": fact_id, "ordinal": previous["ordinal"] + 1 if previous else 1,
        "effective_on": start, "effective_through": through, "active": int(active),
        "values_json": json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(",", ":")),
    }
    return record, previous


def validate_own_review(patient, command, actor, tokens):
    """Validate proposed self-subscriber coverage without changing the record."""
    _plan_change(patient, actor=actor, tokens=tokens, reviewed_self=True, **command)


def change(patient, *, action, effective_on, effective_through=None, fact_id=None, values=None,
           actor=None, tokens=None, reviewed_self=False):
    """Append a coverage version and local event under the caller's practice lock."""
    import frappe

    record, previous = _plan_change(
        patient, action=action, effective_on=effective_on, effective_through=effective_through,
        fact_id=fact_id, values=values, actor=actor, tokens=tokens, reviewed_self=reviewed_self,
    )
    new_version = uuid4().hex
    frappe.get_doc({"doctype": VERSION, **_scope(patient), **record}).insert(
        ignore_permissions=True, set_name=new_version
    )
    row = {**record, "name": new_version}
    _write_event(patient, row, previous)

    affected = [_view(previous, row, history=True)] if previous else []
    affected.append(_view(row, history=True))
    return {
        "before": [_view(previous, history=True)] if previous else [],
        "after": affected,
        "result": _view(row),
    }
