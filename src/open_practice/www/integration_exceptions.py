"""Private EB-15 counts for the sole current integration operator."""

from html import escape

import frappe
from frappe.sessions import get_csrf_token

from open_practice.ehr_history import fingerprint
from open_practice.ehr_transport import config
from open_practice.ehr_wire import Refused
from open_practice.registry.context import RegistryAccessDenied
from open_practice.registry.exception_counts import OPERATE, period_count
from open_practice.registry.frappe_context import DENIED, require_staff_session, resolve_staff_actor
from open_practice.registry.transport import ApiFault, opaque_id


no_cache = 1


def _scope(user):
    try:
        cfg = config("practice")
        scope = cfg["exception_scope"]
        if (isinstance(cfg["tenant"], str) and cfg["tenant"].strip()
                and user.casefold() != cfg["integration_user"].casefold()
                and scope["tenant"] == cfg["tenant"] and scope["practice"] == cfg["practice"]):
            return fingerprint(cfg["tenant"]), opaque_id(scope["registry_practice"])
    except (ApiFault, AttributeError, KeyError, Refused, TypeError):
        pass
    raise RegistryAccessDenied()


def _operator(user):
    tenant, practice = _scope(user)
    actor = resolve_staff_actor(user, practice_id=practice, capability=OPERATE, for_update=True)
    # Look across the practice, including other users. Several grants for one
    # binding still designate one person. Verify exact keys even on insensitive collations.
    rows = frappe.db.sql(
        """SELECT DISTINCT b.name, b.user, b.practice, g.capability
           FROM `tabRegistry Roster Binding` b
           JOIN `tabRegistry Staff Grant` g ON g.roster_binding=b.name
           WHERE b.practice=%s AND b.active=1 AND g.active=1 AND g.capability=%s
             AND (g.office IS NULL OR g.office='')
           LIMIT 2 FOR UPDATE""",
        (practice, OPERATE),
    )
    if len(rows) != 1 or tuple(rows[0]) != (actor.roster_id, user, practice, OPERATE):
        raise RegistryAccessDenied()
    return tenant, actor


def get_context(context):
    """The page shell never embeds the counts."""
    frappe.flags.clinical_change_read = True
    user = frappe.session.user
    if not user or user.casefold() in {"guest", "administrator"}:
        raise frappe.DoesNotExistError
    try:
        _operator(user)
    except RegistryAccessDenied:
        raise frappe.DoesNotExistError from None
    context.csrf_token = escape(get_csrf_token(), quote=True)


@frappe.whitelist(methods=["POST"])
def read_counts():
    frappe.flags.clinical_change_read = True
    frappe.flags.disable_traceback = True
    try:
        user = require_staff_session()
        tenant, actor = _operator(user)
        rows = frappe.db.sql(
            "SELECT day,total FROM ehr_reason_counts WHERE tenant=%s ORDER BY day DESC", (tenant,),
        )
        result = [period_count(day, total) for day, total in rows]
        if require_staff_session() != user or _operator(user) != (tenant, actor):
            raise RegistryAccessDenied()
        return result
    except RegistryAccessDenied:
        raise frappe.PermissionError(DENIED) from None
