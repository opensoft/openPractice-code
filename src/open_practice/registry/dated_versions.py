"""Shared inclusive effective periods for append-only fact versions."""

from datetime import date, timedelta
from uuid import uuid4

from .transport import ApiFault


def windows(rows):
    """Derive historical intervals without rewriting any stored version."""
    groups = {}
    for row in rows:
        groups.setdefault(row["fact_id"], []).append(row)
    result = []
    for fact_id in sorted(groups):
        versions = sorted(groups[fact_id], key=lambda row: (row["effective_on"], row["sequence"]))
        for index, row in enumerate(versions):
            visible = {key: value for key, value in row.items() if key != "sequence"}
            if index + 1 < len(versions):
                next_day = versions[index + 1]["effective_on"]
                if next_day == row["effective_on"]:
                    visible["superseded"] = True
                else:
                    last_day = (date.fromisoformat(next_day) - timedelta(days=1)).isoformat()
                    declared_end = visible["effective_through"]
                    visible["effective_through"] = min(declared_end, last_day) if declared_end else last_day
            result.append(visible)
    return result


def is_current(window, as_of):
    return (
        window["active"]
        and not window.get("superseded")
        and window["effective_on"] <= as_of
        and (window["effective_through"] is None or as_of <= window["effective_through"])
    )


def new_version(rows, kind, fact_id, start, end, *, active, values):
    prior_sequences = [row["sequence"] for row in rows if row["fact_id"] == fact_id]
    return {
        "fact_id": fact_id, "version_id": uuid4().hex, "fact_kind": kind,
        "sequence": max(prior_sequences, default=0) + 1,
        "effective_on": start, "effective_through": end, "active": active, "values": values,
    }


def previous_version(windows, kind, fact_id, day):
    known = [
        item for item in windows
        if item["fact_id"] == fact_id and item["fact_kind"] == kind
        and item["effective_on"] <= day and not item.get("superseded")
    ]
    if not known:
        raise ApiFault(404, "not_found")
    return known[-1]
