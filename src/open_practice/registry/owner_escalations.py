"""Practice-scoped oversight of overdue ownership work."""

from datetime import datetime

import frappe

from . import owner_links, owner_notices, owner_reviews, reviews, audit
from .frappe_context import authorize_request
from .transport import ApiFault


READ_CAPABILITY = "practice.work.read"


def reader(practice, *, for_update=False):
    try:
        return owner_links.manager(practice, for_update=for_update)
    except frappe.PermissionError:
        pass
    except ApiFault as error:
        if error.code != "permission_denied":
            raise
    actor = authorize_request(practice_id=practice, capability=READ_CAPABILITY, for_update=for_update)
    if actor.role != owner_reviews.CONTROLLER_ROLE:
        raise ApiFault(403, "permission_denied")
    return actor


def list_work(actor, *, after, tokens, request_id):
    """Derive the escalation queue from the live holds and their original deadlines."""
    practice = actor.practice_id
    scope = [practice, actor.roster_id]
    deadline = reviews.work_now()
    args = [practice, deadline, practice, deadline, practice, deadline]
    continuation = ""
    if after is not None:
        cursor = tokens.open(after, "owner-escalation-cursor", scope)
        continuation = "WHERE (due_at, kind, work_id) > (%s, %s, %s)"
        args.extend((datetime.fromisoformat(cursor["due"]), cursor["kind"], cursor["work_id"]))
    args.append(owner_links.PAGE_SIZE + 1)

    # The projections carry only overdue item references, assignment and status.
    # Source rows continue to govern the protected review and delivery operations.
    rows = frappe.db.sql(
        f"""SELECT kind, work_id, owner_roster, status, due_at
              FROM (
                SELECT 'owner_review' AS kind, name AS work_id, owner_roster,
                       state AS status, due_at
                  FROM `tab{owner_reviews.REVIEW}`
                 WHERE practice = %s AND due_at < %s AND state = 'pending'
                UNION ALL
                SELECT 'owner_delivery', name, owner_roster, status, due_at
                  FROM `tab{owner_notices.WORK}`
                 WHERE practice = %s AND due_at < %s
                   AND status IN ('open', 'ready_for_delivery', 'delivery_pending', 'delivery_indeterminate')
                UNION ALL
                SELECT 'owner_acknowledgement', n.name, n.owner_roster, n.state, n.due_at
                  FROM `tab{reviews.NOTICE}` AS n
                  JOIN `tab{owner_reviews.REVIEW}` AS source ON source.name = n.owner_review
                                                           AND source.practice = n.practice
                 WHERE n.practice = %s AND n.due_at < %s AND n.state = 'open'
              ) AS overdue
              {continuation}
          ORDER BY due_at, kind, work_id
             LIMIT %s""",
        tuple(args), as_dict=True,
    )
    visible = rows[:owner_links.PAGE_SIZE]
    next_cursor = None
    if len(rows) > owner_links.PAGE_SIZE:
        final = visible[-1]
        next_cursor = tokens.seal("owner-escalation-cursor", scope, {
            "due": final.due_at.isoformat(), "kind": final.kind, "work_id": final.work_id,
        })
    audit.record_event(actor, action="list_owner_escalations", request_id=request_id,
                       subjects=[row.work_id for row in visible])
    return {
        "items": [{**row, "due_at": reviews.format_due_at(row.due_at)} for row in visible],
        "next_cursor": next_cursor,
    }
