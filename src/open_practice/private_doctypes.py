"""Keep app-owned private DocTypes private across Frappe install and sync."""

from functools import lru_cache
import json
from pathlib import Path

import frappe


_MODULE = "Open Practice"
_DEFAULT = ("read", "write", "create", "delete", "report", "export", "share", "print", "email")
_EXTRA = ("select", "submit", "cancel", "amend", "import", "if_owner", "permlevel")


@lru_cache(maxsize=1)
def private_names():
    """Use only shipped definitions with an explicit empty permission table."""
    root = Path(__file__).resolve().parent / "open_practice" / "doctype"
    names = set()
    for path in root.glob("*/*.json"):
        definition = json.loads(path.read_bytes())
        if (definition.get("doctype") == "DocType" and definition.get("module") == _MODULE
                and not definition.get("istable") and definition.get("permissions") == []):
            names.add(definition["name"])
    if not names:
        raise RuntimeError("Private openPractice DocType definitions are missing.")
    return frozenset(names)


def _framework_default(row):
    # Frappe 16 DocType.before_insert adds this standard grant to empty tables.
    return (row.get("role") == "System Manager"
            and all(row.get(key) == 1 for key in _DEFAULT)
            and not any(row.get(key) for key in _EXTRA))


def before_insert(doc, method=None):
    """Intercept the framework default before a metadata reload can persist it."""
    if (doc.get("module") != _MODULE or doc.get("custom") or doc.get("istable")
            or doc.get("name") not in private_names()):
        return
    rows = doc.get("permissions") or []
    if len(rows) == 1 and _framework_default(rows[0]):
        doc.set("permissions", [])
    elif rows:
        raise frappe.ValidationError("Unexpected direct grants on a private openPractice DocType.")


def reconcile():
    """First install sync runs before app hooks are registered. Repair earlier installs too."""
    names = sorted(private_names())
    owned = frappe.db.get_values(
        "DocType", filters={"name": ["in", names], "module": _MODULE, "custom": 0, "istable": 0},
        fieldname="name", pluck=True, for_update=True,
    )
    if set(owned) != set(names):
        raise frappe.ValidationError("Private openPractice DocType ownership could not be verified.")
    filters = {"parent": ["in", names], "parenttype": "DocType", "parentfield": "permissions"}
    rows = frappe.db.get_values("DocPerm", filters, "*", as_dict=True, for_update=True)
    # The standard row lock may have waited on another transaction. Read current
    # overrides after acquiring it so an intervening grant cannot go unnoticed.
    custom = {"parent": ["in", names]}
    if frappe.db.get_value("Custom DocPerm", custom, "name", for_update=True):
        raise frappe.ValidationError("Review custom grants on private openPractice DocTypes before continuing.")
    parents = {row["parent"] for row in rows}
    if len(parents) != len(rows) or not all(_framework_default(row) for row in rows):
        raise frappe.ValidationError("Unexpected standard grants on private openPractice DocTypes.")
    if rows:
        frappe.db.delete("DocPerm", {**filters, "name": ["in", [row["name"] for row in rows]]})
        for parent in sorted(parents):
            frappe.clear_cache(doctype=parent)
    if (frappe.db.get_value("DocPerm", filters, "name", for_update=True)
            or frappe.db.get_value("Custom DocPerm", custom, "name", for_update=True)):
        raise frappe.ValidationError("Direct grants remain on private openPractice DocTypes.")
