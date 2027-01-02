"""Only opaque actions issued to the current browser can reach these handlers."""

import frappe

from . import family, rounds


def dispatch(view, command, data):
    if command == "home":
        return family.home(view)
    if command in {"intake", "submit"}:
        return family.intake(view, command, data)
    if command in {"review", "approve"}:
        return family.decisions(view, command, data)
    if command in {"family", "find", "confirm"}:
        return family.schedule(view, command, data)
    if command in {"site", "draft", "request", "standing", "clear"}:
        return rounds.facility(view, command, data)
    if command == "cover":
        return rounds.confirm(view, data)
    if command == "plan":
        return rounds.plan(view)
    raise frappe.PermissionError
