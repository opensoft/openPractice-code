"""Owner-scoped site reservations. The HTTP process never creates databases."""
import json

import frappe
from frappe.utils.password import decrypt

from .ehr_admission import check, pair_id
from .ehr_history import fingerprint
from .openchart_reservation import destination, public_state, reference, resolve_route

MODE = "synthetic-sites-v1"


def enabled():
    return (frappe.local.site == "practice-qa.localhost"
            and frappe.conf.get("open_practice_practicelab") == 1
            and frappe.conf.get("ehr_exchange") == {"workspace_mode": MODE})


def read(doc, *, lock=False):
    check(enabled())
    ref = reference(doc)
    rows = frappe.db.sql(
        "SELECT state,hostname,started_by FROM ehr_chart_site WHERE request_ref=%s"
        + (" FOR UPDATE" if lock else ""), (ref,), as_dict=True,
    )
    if not rows:
        return None
    row = rows[0]
    check(row.hostname == destination(ref)[0] and row.started_by == fingerprint([ref, doc.practice_admin]))
    return public_state(row.state)


def reserve(doc):
    # The owner API locks the saved setup before checking or inserting.
    existing = read(doc, lock=True)
    if existing:
        return existing
    ref = reference(doc)
    frappe.db.sql(
        """INSERT INTO ehr_chart_site (request_ref,setup_name,hostname,started_by,state,created_at)
           VALUES (%s,%s,%s,%s,'queued',UNIX_TIMESTAMP())""",
        (ref, doc.name, destination(ref)[0], fingerprint([ref, doc.practice_admin])),
    )
    return public_state("queued")


def route():
    actor = frappe.session.user
    check(enabled() and actor not in ("Guest", "Administrator"), "not_authorized")
    rows = frappe.db.sql(
        """SELECT request_ref,hostname,pair,state,operator,integration_user,route_data
           FROM ehr_chart_site WHERE state='connected' AND (operator=%s OR integration_user=%s)""",
        (actor, actor), as_dict=True,
    )
    check(len(rows) == 1, "not_authorized")
    row = rows[0]
    cfg = json.loads(decrypt(row.route_data))
    return resolve_route(row, cfg, pair_id(cfg), actor)


def check_enrollment(cfg):
    """Local worker only. Refuse unreserved peers and unrelated legacy sites."""
    import os

    check(enabled() and os.getenv("QA_EHR_DISPOSABLE") == "1" and not getattr(frappe.local, "request", None))
    check(cfg["local_site"] == frappe.local.site and cfg["role"] == "practice" and not cfg["links"])
    rows = frappe.db.sql(
        """SELECT request_ref,hostname,state FROM ehr_chart_site WHERE pair=%s FOR UPDATE""",
        (pair_id(cfg),), as_dict=True,
    )
    check(len(rows) == 1 and rows[0].state == "provisioning")
    ref = rows[0].request_ref
    check(cfg["peer_site"] == rows[0].hostname == destination(ref)[0])
    check(cfg["tenant"] == "SYN-" + ref and cfg["chart"] == "SYN-CHART-" + ref)
    check(not frappe.db.sql(
        """SELECT 1 FROM ehr_control c LEFT JOIN ehr_chart_site s ON c.pair=s.pair
           WHERE s.pair IS NULL LIMIT 1 FOR UPDATE"""
    ), "reconciliation_required")
    if not frappe.db.sql("SELECT 1 FROM ehr_control WHERE pair=%s FOR UPDATE", (pair_id(cfg),)):
        for table in ("audit", "workspace", "outbox"):
            check(not frappe.db.sql(f"SELECT 1 FROM ehr_{table} WHERE pair=%s LIMIT 1 FOR UPDATE",
                                    (pair_id(cfg),)), "reconciliation_required")
        issuer = fingerprint([cfg["tenant"], cfg["chart"]])
        check(not frappe.db.sql("SELECT 1 FROM ehr_receipts WHERE issuer=%s LIMIT 1 FOR UPDATE", (issuer,)))
