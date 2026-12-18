"""Wire validation for the dated facts command and date-based projections."""

from datetime import date, datetime, timezone
import re
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .transport import ApiFault, closed_fields, opaque_id


CONTACT_KINDS = {"phone", "email", "postal_address"}
ACTIONS = {"create", "revise", "deactivate", "reactivate"}


def fact_capability(payload):
    kind = payload.get("fact_kind")
    if isinstance(kind, str):
        if kind in CONTACT_KINDS:
            return "patient.contact.update"
        if kind == "coverage":
            return "patient.coverage.update"
        if kind == "guarantor_assignment":
            return "patient.guarantor.update"
        if kind == "communication_instruction":
            return "patient.communication.update"
    raise ApiFault(400, "invalid_request")


def _date(value):
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
        raise ApiFault(400, "invalid_request")
    try:
        parsed = date.fromisoformat(value)
    except ValueError:
        raise ApiFault(400, "invalid_request") from None
    if parsed.year < 1000:
        raise ApiFault(400, "invalid_request")
    return parsed.isoformat()


def parse_read_date(payload):
    return _date(payload["as_of"]) if "as_of" in payload else None


def _local_time(zone_name, *, now=None):
    try:
        zone = timezone.utc if zone_name == "UTC" else ZoneInfo(zone_name)
    except (TypeError, ValueError, ZoneInfoNotFoundError):
        raise ApiFault(503, "temporarily_unavailable") from None
    instant = now if now is not None else datetime.now(timezone.utc)
    return instant.astimezone(zone)


def calendar_date(zone_name, *, now=None):
    return _local_time(zone_name, now=now).date().isoformat()


def practice_local_time(practice, *, now=None):
    import frappe
    from frappe.utils import get_system_timezone

    zone = frappe.db.get_value("Registry Practice", practice, "time_zone", for_update=True)
    return _local_time(zone or get_system_timezone(), now=now)


def practice_calendar_day(practice):
    return practice_local_time(practice).date().isoformat()


def parse_fact_command(payload):
    closed_fields(
        payload,
        {"practice_id", "patient_id", "expected_revision", "fact_kind", "action", "effective_on"},
        {"effective_through", "fact_id", "values", "review_id", "relationship_id", "expected_version_id"},
    )
    fact_capability(payload)
    kind = payload["fact_kind"]
    action = payload["action"]
    if not isinstance(action, str) or action not in ACTIONS:
        raise ApiFault(400, "invalid_request")
    if "review_id" in payload:
        opaque_id(payload["review_id"])
        raise ApiFault(409, "action_held")

    scope = {"relationship_id", "expected_version_id"} & payload.keys()
    if scope and kind != "communication_instruction":
        raise ApiFault(400, "invalid_request")
    if "relationship_id" in scope and action != "create" and "expected_version_id" not in scope:
        raise ApiFault(400, "invalid_request")
    if action == "create" and "expected_version_id" in scope:
        raise ApiFault(400, "invalid_request")
    start = _date(payload["effective_on"])
    raw_end = payload.get("effective_through")
    end = _date(raw_end) if raw_end is not None else None
    if end is not None and end < start:
        raise ApiFault(400, "invalid_request")

    if action == "create":
        if "fact_id" in payload:
            raise ApiFault(400, "invalid_request")
        fact_id = None
    else:
        fact_id = opaque_id(payload.get("fact_id"))

    values = payload.get("values")
    if action in {"create", "revise"} or (kind == "coverage" and action == "reactivate" and "values" in payload):
        if not isinstance(values, dict):
            raise ApiFault(400, "invalid_request")
    elif "values" in payload or (action == "deactivate" and "effective_through" in payload):
        raise ApiFault(400, "invalid_request")

    return {
        "fact_kind": payload["fact_kind"],
        "action": action,
        "effective_on": start,
        "effective_through": end,
        "fact_id": fact_id,
        "values": values,
        **{key: opaque_id(payload[key]) for key in scope},
    }
