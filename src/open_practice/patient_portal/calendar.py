"""Render a neutral calendar attachment from an already authorized appointment projection."""

from datetime import datetime, timezone
import re
from uuid import UUID
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


def _utc(value: datetime) -> datetime:
    if not isinstance(value, datetime) or value.utcoffset() is None:
        raise ValueError("Calendar timestamps must include an offset.")
    return value.astimezone(timezone.utc)


def _stamp(value: datetime) -> str:
    return value.strftime("%Y%m%dT%H%M%SZ")


def _fold(line: str) -> bytes:
    parts = []
    current = bytearray()
    for character in line:
        encoded = character.encode("utf-8")
        if len(current) + len(encoded) > 75:
            parts.append(bytes(current))
            current = bytearray(b" ")
        current.extend(encoded)
    parts.append(bytes(current))
    return b"\r\n".join(parts)


def render_appointment_calendar(
    *,
    calendar_uid: UUID,
    starts_at: datetime,
    time_zone: str,
    issued_at: datetime,
    ends_at: datetime | None = None,
    location: str | None = None,
) -> bytes:
    """Use the caller's calendar-specific UID and approved public site label."""
    if not isinstance(calendar_uid, UUID) or calendar_uid.version != 4:
        raise ValueError("A calendar export needs an opaque UUIDv4.")
    starts = _utc(starts_at)
    ends = _utc(ends_at) if ends_at is not None else None
    if ends is not None and ends <= starts:
        raise ValueError("The appointment end must follow its start.")
    try:
        local_start = starts.astimezone(ZoneInfo(time_zone))
    except (TypeError, ValueError, ZoneInfoNotFoundError):
        raise ValueError("The appointment needs a valid IANA time zone.") from None

    lines = [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        "PRODID:-//openPractice//Patient Portal//EN",
        "BEGIN:VEVENT",
        f"UID:{calendar_uid}",
        f"DTSTAMP:{_stamp(_utc(issued_at))}",
        f"DTSTART:{_stamp(starts)}",
        "SUMMARY:Appointment",
        f"DESCRIPTION:Appointment time {local_start:%Y-%m-%d %H:%M} ({time_zone})",
    ]
    if ends is not None:
        lines.append(f"DTEND:{_stamp(ends)}")
    if location is not None:
        if (
            not isinstance(location, str)
            or not location.strip()
            or re.search(r"[\x00-\x1f\x7f@]|://|www\.", location, re.I)
            or re.match(r"\s*(?:[/\\?]|\.{1,2}[/\\]|[a-z][a-z0-9+.-]*:\S)", location, re.I)
        ):
            raise ValueError("The calendar location must be a public site label.")
        escaped = location.replace("\\", "\\\\").replace(",", "\\,").replace(";", "\\;")
        lines.append(f"LOCATION:{escaped}")
    lines += ["END:VEVENT", "END:VCALENDAR"]
    return b"\r\n".join(_fold(line) for line in lines) + b"\r\n"
