"""T026 staff override on a fresh disposable installed browser fixture, without HTTP."""

import json

import frappe
import installed_recovery as f
import t026_control as control
import t026_store
from t026_host import _t026 as app

from open_practice.patient_portal.workflows import Held, SlotTaken

REASON = "approved_extra_capacity"


def book(patient, nonce, reason="", *, user=f.bench.REGISTRAR):
    frappe.set_user(user)
    with app.portal_command() as owner:
        return owner.staff_book(f.STAFF, patient, nonce, "s", reason=reason, target_revision=1)


def refused(error, *args, **kwargs):
    try:
        book(*args, **kwargs)
    except Held as exc:
        # A full slot is not evidence that a missing grant or invalid reason was checked.
        assert type(exc) is error
        return
    raise AssertionError("Unexpected staff booking")


def schedule_grant(active):
    f.db.lock()
    frappe.db.set_value("Registry Staff Grant", "t026-schedule", "active", int(active))
    f.db.commit()


def verify_bookings(first, extra):
    f.db.lock()
    expected = {first: f.pid, extra: f.other}
    assert len(expected) == 2
    assert all(f.count(table) == 2 for table in ("visits", "commands", "history", "audit"))
    assert frappe.db.count("OpenPractice Desk Appointment", {"registry_practice": f.A}) == 2
    rows = frappe.db.sql("""
        SELECT v.id, v.patient, d.events
          FROM t026_visits v
          JOIN `tabOpenPractice Desk Appointment` d ON d.name=v.appointment AND d.registry_patient=v.patient
          JOIN t026_history h ON h.visit=v.id AND h.prior_slot IS NULL AND h.next_slot=v.slot
          JOIN t026_commands c ON c.visit=v.id AND c.patient=v.patient AND c.outcome='confirmed'
         WHERE v.slot='s' AND v.state='confirmed' AND v.version=1 AND v.eligible=1
           AND d.registry_practice=%s AND d.registry_office=%s AND d.registry_provider=%s
           AND d.day=%s AND d.slot='09:00' AND d.location='clinic' AND d.mode='in-person' AND d.stage='scheduled'
    """, (f.A, f.OFF, f.bench.RENDERER, f.day))
    assert {thread: patient for thread, patient, _ in rows} == expected
    for _, _, events in rows:
        event, = json.loads(events)
        assert (event["stage"], event["recorded_by"]) == ("scheduled", f.bench.REGISTRAR)
    audit = f.db.execute("SELECT actor,patient,outcome FROM audit WHERE action='appointment' AND at>0")
    assert {(row["actor"], row["patient"], row["outcome"]) for row in audit} == {
        (f.STAFF, f.pid, "confirmed"), (f.STAFF, f.other, REASON),
    }
    assert f.count("access") == f.count("checkout") == 0
    frappe.db.rollback()


def exercise():
    """Run once after t026_control.seed on an otherwise unused site."""
    f.db.lock()
    f.db.execute("INSERT INTO people VALUES(?,?,?,'Second guest',1,NULL,NULL,1,1)", (f.other, f.A, f.OFF))
    f.db.commit()
    outcome, first = book(f.pid, "ordinary")
    assert outcome == "confirmed"
    refused(SlotTaken, f.other, "full")
    refused(Held, f.other, "extra", REASON)

    grant = (f.STAFF, f.A, f.OFF, "override")
    f.db.lock()
    f.db.execute("INSERT INTO grants VALUES(?,?,?,?)", grant)
    f.db.commit()
    refused(Held, f.other, "extra", REASON, user="Guest")
    frappe.set_user(f.bench.REGISTRAR)
    schedule_grant(False)
    refused(Held, f.other, "extra", REASON)
    schedule_grant(True)
    refused(Held, f.other, "extra", "unapproved")
    refused(SlotTaken, f.other, "without-reason")
    refused(SlotTaken, f.pid, "same-patient", REASON)

    outcome, extra = book(f.other, "extra", REASON)
    assert outcome == "confirmed"
    assert book(f.other, "extra", REASON) == (outcome, extra)
    refused(Held, f.other, "extra")  # Same nonce, different intent.
    schedule_grant(False)
    refused(Held, f.other, "extra", REASON)
    schedule_grant(True)
    assert book(f.other, "extra", REASON) == (outcome, extra)
    f.db.lock()
    removed = f.db.execute("DELETE FROM grants WHERE actor=? AND practice=? AND office=? AND capability=?", grant)
    assert removed.rowcount == 1
    f.db.commit()
    refused(Held, f.other, "extra", REASON)
    refused(Held, f.other, "after-withdrawal", REASON)
    assert book(f.pid, "ordinary") == ("confirmed", first)
    verify_bookings(first, extra)


def main():
    f.db = f.connect(portal_host=True)
    try:
        t026_store.check_browser_storage(installed=False)
        initial = control.seed(account_free=True)
        t026_store.check_browser_storage(installed=True)
        exercise()
        assert f.sequence() >= initial
        t026_store.check_browser_storage(installed=True)
        print("PASS installed staff override, two scheduled visits, one authorized exception, retries and revocations")
    finally:
        frappe.db.rollback()
        frappe.destroy()


if __name__ == "__main__":
    main()
