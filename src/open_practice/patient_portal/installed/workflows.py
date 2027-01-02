"""Only opaque actions issued to the current browser can reach these handlers."""

import frappe

from . import booking, confirmations, family, fixed, rounds


def dispatch(view, command, data):
    if command == "home":
        return family.home(view)
    if command in {"intake", "submit"}:
        return family.intake(view, command, data)
    if command in {"review", "approve"}:
        return family.decisions(view, command, data)
    if command in {"family", "find", "confirm"}:
        return family.schedule(view, command, data)
    if command in {"cancel_pick", "cancel_review", "cancel_confirm"}:
        return family.changes(view, command, data)
    if command in {"move_pick", "move_review", "move_confirm"}:
        return family.move(view, command, data)
    if command in {"book_review", "book_confirm"}:
        return booking.handle(view, command, data)
    if command in {"fixed_review", "fixed_confirm"}:
        return fixed.handle(view, command, data)
    if command in {"ack_review", "ack_confirm"}:
        return confirmations.handle(view, command, data)
    if command in {"resident_dates", "resident_review", "resident_confirm"}:
        return rounds.request_change(view, command, data)
    if command in {"team_review", "team_confirm"}:
        return rounds.team(view, command, data)
    if command in {"site", "draft", "request", "standing", "clear"}:
        return rounds.facility(view, command, data)
    if command == "cover":
        return rounds.confirm(view, data)
    if command == "plan":
        return rounds.plan(view)
    raise frappe.PermissionError
