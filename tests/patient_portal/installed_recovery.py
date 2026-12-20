"""Test T026 on a freshly seeded disposable Frappe v16 acceptance site."""

import json
import os
from pathlib import Path
import subprocess
import sys
import time
from unittest.mock import patch

import frappe
import registry_bench_acceptance as bench
import t026_store

from open_practice.patient_portal.registry_email import RegistryContacts
from open_practice.patient_portal.workflows import CancellationChanged, Held, Portal
from open_practice.registry import audit, contacts, patients, privacy
from open_practice.registry.api import v1
from open_practice.registry.context import RegistryGrant
from open_practice.registry.frappe_context import resolve_staff_actor

A, B, OFF, STAFF = bench.PRACTICE_A, bench.PRACTICE_B, bench.OFFICE_A, bench.BINDING_A
EMAIL = "registry@example.invalid"
SMS = "+13035550164"
sent = []


def connect(*, portal_host=False):
    if not __debug__ or bench.SITE != "registry.localhost":
        raise RuntimeError("Use the disposable registry bench with assertions enabled")
    frappe.init(site=bench.SITE, sites_path=str(Path.cwd()))
    frappe.connect()
    bench.require_disposable_site(frappe)
    expected = {"frappe", "open_practice"}
    if portal_host:
        assert frappe.conf.get("open_practice_portal_host_app") == "t026_host"
        expected.add("t026_host")
    assert set(frappe.get_installed_apps()) == expected
    return t026_store.Connection(A)


def sequence():
    try:
        return audit.verify_practice(A)
    finally:
        frappe.db.rollback()


def prepare(*, with_visit=True, claim=False):
    db.lock()
    bench.insert_fixture(
        frappe, "Registry Staff Grant", "t026-communication", roster_binding=STAFF,
        role=bench.ROLE, capability=privacy.RESOLVE_CAPABILITY, office=OFF, active=1,
    )
    # Match the local Colorado synthetic roster only in the isolated claim rehearsal.
    identity = dict(
        legal_name={"given": ["EXAMPLE"], "family": "ROSTERTEST"},
        birth_date="1950-01-01", administrative_sex="female",
    ) if claim else dict(
        legal_name={"single": "Synthetic Portal Guest"},
        birth_date="1991-04-13", administrative_sex="unknown",
    )
    person = patients.create_patient(A, OFF, patients.parse_registration(identity))
    day = v1._practice_day(A)
    for kind, values in [
        ("email", dict(address=EMAIL)),
        ("phone", dict(number=SMS, use="mobile", preferred=True)),
    ]:
        contacts.change(person, fact_kind=kind, action="create", effective_on=day, values=values)
    patient = person["patient_id"]
    db.execute("INSERT INTO practices VALUES(?,1,'processor-A')", (A,))
    # Deliberately stale. The installed registry must own contact selection.
    db.execute("INSERT INTO people VALUES(?,?,?,'Test',1,'stale@example.invalid','+13035550122',1,1)",
               (patient, A, OFF))
    for capability in ("invite", "issue_visit", "issue_payment"):
        db.execute("INSERT INTO grants VALUES(?,?,?,?)", (STAFF, A, OFF, capability))
    if with_visit:
        now = int(time.time())
        db.execute("INSERT INTO slots VALUES('s',?,?,'Example','West',?,?,'America/Denver',1,0,0,'Check in',1)",
                   (A, OFF, now + 3600, now + 4200))
        db.execute("INSERT INTO visits VALUES('v',?,'s','confirmed',1,'fixture',1)", (patient,))
    for bill in ("m", "n"):
        db.execute("INSERT INTO money VALUES(?,?,1275,'Visit share',1,1,1,1)", (bill, patient))
    db.commit()
    return patient


def actor():
    return resolve_staff_actor(
        frappe.session.user, practice_id=A, office_id=OFF,
        capability=privacy.RESOLVE_CAPABILITY, for_update=True,
    )


def authority():
    staff = actor()
    return RegistryGrant(
        frappe.session.user, staff.roster_id, staff.party_id, staff.practice_id, staff.role,
        "human", frozenset([privacy.RESOLVE_CAPABILITY]), frozenset([staff.office_id]), True,
    )


def call(name, *args, user=None, **kwargs):
    frappe.set_user(user or ("Guest" if name.startswith("guest") else bench.REGISTRAR))
    contact = RegistryContacts(frappe.session.user, authority, patients.get_patient,
                               v1._practice_day, v1._handle_key())
    staged = []
    portal = Portal(db, lambda: int(time.time()), lambda *item: staged.append(item), registry_email=contact)
    try:
        with portal.command() as service:
            answer = getattr(service, name)(*args, **kwargs)
        # Synthetic handoff only. Never release staged messages on commit failure.
        sent.extend(staged)
        return answer
    finally:
        frappe.db.rollback()


def grant(active):
    db.lock()
    frappe.db.set_value("Registry Staff Grant", "t026-communication", "active", int(active))
    # This isolated fixture owns the grant transition. Retire outstanding
    # work in the same transaction, even if staff return before the next read.
    if not active:
        db.execute("UPDATE invites SET state='stopped',secret=NULL WHERE actor=? "
                   "AND state IN ('preview','confirmed') AND patient IN "
                   "(SELECT id FROM people WHERE practice=? AND office=?)", (STAFF, A, OFF))
    db.commit()


def instruction(code, prior=None):
    db.lock()
    change = privacy.change(
        patients.get_patient(A, pid), action="deactivate" if prior else "create",
        effective_on=v1._practice_day(A), effective_through=None,
        fact_id=prior["fact_id"] if prior else None,
        expected_version_id=prior["version_id"] if prior else None,
        values=None if prior else dict(restrictions=[code], source_ref="synthetic-instructions"),
    )
    db.commit()
    return change["result"]


def refused(method, *args, **opts):
    try:
        call(method, *args, **opts)
    except Held:
        return
    raise AssertionError("Expected refusal")


def send(purpose, target):
    prior = len(sent)
    assert call("issue", STAFF, pid, purpose, target)
    assert len(sent) == prior + 1 and sent[-1][:2] == (purpose, EMAIL if purpose == "visit" else SMS)
    return sent[-1][-1]


def confirm():
    key, state, masked = call("preview", STAFF, pid)
    assert state == "preview" and masked == "r***@example.invalid"
    assert call("advance", STAFF, key) == "confirmed"
    return key


def count(table):
    return scalar("SELECT count(*) FROM " + table)


def scalar(query):
    return next(iter(db.execute(query).fetchone().values()))


def hold_state():
    data = (
        frappe.db.count("Registry Contact Hold", {"practice": A}),
        frappe.db.count("Registry Audit Event", {"practice": A}),
        scalar("SELECT count(*) FROM audit WHERE action='guest_payment' AND outcome='held'"),
        scalar("SELECT count(*) FROM links WHERE target='n' AND revoked=0"),
        count("audit"),
    )
    frappe.db.rollback()
    return data


def bill_state():
    data = (
        scalar("SELECT amount FROM money WHERE id='n'"),
        count("paid"),
        scalar("SELECT count(*) FROM documents WHERE bill='n' AND kind='Receipt'"),
        scalar("SELECT count(*) FROM audit WHERE action='payment' AND outcome='posted'"),
        count("audit"),
    )
    frappe.db.rollback()
    return data


def settle():
    return call("confirm_processor", checkout=scalar("SELECT id FROM checkout WHERE bill='n'"),
                account="processor-A", currency="USD", amount=1275, event="synthetic-recovery")


def interrupt(phase, status):
    # The child opens its own connection. Only the phase name crosses argv.
    frappe.db.rollback()
    proc = subprocess.run([sys.executable, "-B", "-u", __file__, phase], timeout=45)
    assert proc.returncode == status, (phase, proc.returncode)
    frappe.db.rollback()


def child(phase):
    if phase in ("held-before", "held-after"):
        def stop(*args, **kwargs):
            if phase == "held-before":
                assert frappe.db.count("Registry Contact Hold", {"practice": A}) == 3
                assert scalar("SELECT count(*) FROM audit WHERE action='guest_payment' AND outcome='held'") == 2
                assert scalar("SELECT count(*) FROM links WHERE target='n' AND revoked=0") == 0
            os._exit(71 if phase == "held-before" else 72)

        # Check both sides of the real database commit. The second interruption
        # happens before publication to the separate registry anchor.
        hook = "commit_and_anchor" if phase == "held-before" else "_append_checkpoint"
        with patch.object(audit, hook, stop):
            call("issue", STAFF, scalar("SELECT id FROM people"), "payment", "n")
    elif phase == "paid-before":
        def stop_after_posting(*args):
            assert count("paid") == 2
            assert scalar("SELECT amount FROM money WHERE id='n'") == 0
            assert scalar("SELECT count(*) FROM documents WHERE bill='n' AND kind='Receipt'") == 1
            os._exit(73)

        with patch.object(audit, "commit_and_anchor", stop_after_posting):
            settle()
    elif phase == "paid-after":
        assert settle()
        os._exit(74)  # the caller never received the result
    raise AssertionError("Expected a controlled interruption")


def recovery(new_payment):
    print("STEP interrupted contact restriction before and after commit", flush=True)
    notice = instruction("no_text_messages")
    anchor = sequence()
    previous = hold_state()
    assert previous[3] == 1
    interrupt("held-before", 71)
    assert hold_state() == previous and sequence() == anchor
    interrupt("held-after", 72)
    current = hold_state()
    assert current[0] == previous[0] + 1 and current[1] > previous[1]
    assert current[2] == previous[2] + 1 and current[3] == 0 and current[4] > previous[4]
    try:
        sequence()
    except audit.AuditUnavailable:
        pass
    else:
        raise AssertionError("Unpublished registry tail was not detected")
    db.commit()
    repaired = sequence()
    assert repaired == anchor + current[1] - previous[1]
    db.commit()
    assert hold_state() == current and sequence() == repaired
    instruction("no_text_messages", notice)
    refused("guest_checkout", new_payment)
    fresh = send("payment", "n")
    assert call("guest_checkout", fresh)
    assert count("checkout") == 2
    print("STEP interrupted payment before commit and before response", flush=True)
    initial = bill_state()
    assert initial[:4] == (1275, 1, 0, 1)
    interrupt("paid-before", 73)
    assert bill_state() == initial
    interrupt("paid-after", 74)
    posted = bill_state()
    assert posted == (0, 2, 1, 2, initial[-1] + 1)
    token = scalar("SELECT receipt FROM paid WHERE event='synthetic-recovery'")
    assert token and settle() == token and bill_state() == posted
    assert scalar("SELECT id FROM documents WHERE bill='n' AND kind='Receipt'") == token
    assert count("acknowledgments") == 1 and count("checkout") == 2
    assert count("access") == count("pending") == 0
    assert not frappe.db.exists("Registry Contact Hold", {"practice": B})
    snapshot = db.execute("SELECT * FROM audit").fetchall()
    assert all(item not in repr(snapshot) for item in [EMAIL, SMS]+[q[2] for q in sent])
    return dict(interruptions=4, held_rollback=True, held_durable=True, valid_tail_detected=True,
                anchor_replay_stable=True, payment_rollback=True, lost_response_replay=True,
                held_delta=current[0] - previous[0], registry_delta=current[1] - previous[1],
                portal_delta=current[4] - previous[4], checkout=count("checkout"), postings=count("paid"),
                receipts=count("documents"), acknowledgment=count("acknowledgments"),
                portal_audit=len(snapshot), verified_sequence=sequence())


def seed_pending_cancellation():
    """Fixture for the staff decision only. No patient login or access grant."""
    db.lock()
    visit = db.execute("SELECT patient,version,state FROM visits WHERE id='v'").fetchone()
    assert visit["state"] == "confirmed"
    version = visit["version"]
    db.execute("INSERT INTO commands VALUES(?,?,?,'pending','v')",
               (visit["patient"], f"cancel-{version}", repr(("cancel", "v", version))))
    db.execute("UPDATE visits SET state='pending' WHERE id='v'")
    db.commit()


def prelock_cancellation():
    """A second connection declines the displayed request and a new one arrives."""
    db.lock()
    db.execute("INSERT INTO grants VALUES(?,?,?,'schedule')", (STAFF, A, OFF))
    db.execute("UPDATE slots SET review=1 WHERE id='s'")
    seed_pending_cancellation()
    for version, approve in ((1, True), (2, False)):
        frappe.db.rollback()
        statement = "SELECT version FROM t026_visits WHERE id='v' AND state='pending'"
        assert frappe.db.sql(statement)[0][0] == version
        subprocess.run([sys.executable, "-B", "-u", __file__, "renew-cancellation"], check=True, timeout=60)
        assert frappe.db.sql(statement)[0][0] == version  # Still the old snapshot.
        db.lock()
        assert db.execute("SELECT outcome FROM commands WHERE nonce=?",
                          (f"cancel-{version}",)).fetchone()["outcome"] == "declined"
        try:
            call("resolve_cancel", STAFF, pid, "v", version=version, approve=approve)
        except CancellationChanged:
            pass
        else:
            raise AssertionError("An old staff decision resolved a replacement request")
        assert frappe.db.sql(statement)[0][0] == version + 1
        assert scalar("SELECT count(*) FROM commands WHERE outcome='pending'") == 1
        assert count("cancellations") == 0
    call("resolve_cancel", STAFF, pid, "v", version=3, approve=False)
    assert count("access") == 0


def prelock_snapshot():
    """Another connection retires the attempt after a caller has read its earlier state."""
    original = frappe.db.sql("SELECT @@tx_isolation")[0][0]
    assert original in {"READ-COMMITTED", "REPEATABLE-READ"}
    # Only change this disposable test connection. A normal read must see
    # the old revision across the other connection's two commits.
    if original == "READ-COMMITTED":
        frappe.db.sql("SET SESSION TRANSACTION ISOLATION LEVEL REPEATABLE READ")
    try:
        for dispatch in (False, True):
            key = confirm() if dispatch else call("preview", STAFF, pid)[0]
            expected = "confirmed" if dispatch else "preview"
            frappe.db.rollback()
            statement = "SELECT state FROM t026_invites WHERE id=%s"
            assert frappe.db.sql(statement, (key,))[0][0] == expected
            subprocess.run([sys.executable, "-B", "-u", __file__, "restore-grant"], check=True, timeout=60)
            assert frappe.db.sql(statement, (key,))[0][0] == expected
            # The regular application read must be current after the practice
            # lock even though this caller still has a repeatable read snapshot.
            db.lock()
            assert db.execute("SELECT state FROM invites WHERE id=?", (key,)).fetchone()[0] == "stopped"
            refused("advance", STAFF, key, dispatch=dispatch)
            assert not sent
            assert frappe.db.sql(statement, (key,))[0][0] == "stopped"
        print("STEP independent cancellation decisions on a repeatable read snapshot")
        prelock_cancellation()
        frappe.db.rollback()
        current = "SELECT eligible FROM t026_money WHERE id='n'"
        assert frappe.db.sql(current)[0][0] == 1
        subprocess.run([sys.executable, "-B", "-u", __file__, "withdraw-balance"], check=True, timeout=60)
        assert frappe.db.sql(current)[0][0] == 1
        db.lock()
        assert db.execute("SELECT eligible FROM money WHERE id='n'").fetchone()[0] == 0
        assert count("checkout") == 0
        db.execute("UPDATE money SET eligible=1 WHERE id='n'")
        db.commit()
    finally:
        if original == "READ-COMMITTED":
            frappe.db.sql("SET SESSION TRANSACTION ISOLATION LEVEL READ COMMITTED")
        frappe.db.rollback()
    return dict(preview=True, confirmed=True, separate_connection=True,
                stale_snapshot=True, initial_isolation=original, deliveries=0,
                stale_balance_refused=True, stale_cancellation_approval_refused=True, stale_cancellation_decline_refused=True)


def invitations():
    assert call("preview", STAFF, pid, user=bench.OTHER_REGISTRAR)[1] == "stopped"
    for dispatch in (False, True):
        key = confirm() if dispatch else call("preview", STAFF, pid)[0]
        grant(False)
        grant(True)
        refused("advance", STAFF, key, dispatch=dispatch)
        assert db.execute("SELECT state FROM invites WHERE id=?", (key,)).fetchone()[0] == "stopped"
    assert not sent
    assert call("advance", STAFF, confirm(), dispatch=True) == "sent"
    assert len(sent) == 1 and sent[0][:2] == ("email", EMAIL)


def interrupted_handoff():
    prior = (len(sent), count("links"), count("audit"), sequence())
    with patch.object(db, "commit", side_effect=InterruptedError):
        try:
            call("issue", STAFF, pid, "visit", "v")
        except InterruptedError:
            pass
        else:
            raise AssertionError("Expected failure before handoff")
    assert (len(sent), count("links"), count("audit"), sequence()) == prior


def guest_tasks():
    db.execute("UPDATE practices SET enabled=0")
    db.commit()
    interrupted_handoff()
    visit = send("visit", "v")
    pay = send("payment", "m")
    pay2 = send("payment", "n")
    email = instruction("no_email")
    refused("guest_ack", visit)
    assert call("guest", pay, "payment")["amount"] == 1275
    assert call("issue", STAFF, pid, "visit", "v") is None and len(sent) == 4
    instruction("no_email", email)
    refused("guest", visit, "visit")
    visit = send("visit", "v")
    text = instruction("no_text_messages")
    refused("guest_checkout", pay)
    assert call("issue", STAFF, pid, "payment", "m") is None and len(sent) == 5
    assert call("guest_ack", visit) == call("guest_ack", visit) == "Acknowledged"
    instruction("no_text_messages", text)
    refused("guest_checkout", pay)
    refused("guest_checkout", pay2)
    assert count("checkout") == 0
    fresh = send("payment", "m")
    checkout = call("guest_checkout", fresh)
    assert call("guest_checkout", fresh) == checkout
    for _ in range(2):
        call("confirm_processor", checkout=checkout, account="processor-A", currency="USD",
             amount=1275, event="synthetic-paid")
    assert count("acknowledgments") == count("checkout") == count("paid") == 1
    assert count("access") == count("pending") == 0
    assert scalar("SELECT COUNT(*) FROM documents WHERE kind='Receipt'") == 1
    assert scalar("SELECT COUNT(*) FROM audit WHERE outcome='contact_changed'") == 2


def between_reads():
    link = send("payment", "n")
    instruction("no_text_messages", instruction("no_text_messages"))
    refused("guest", link, "payment")
    db.execute("UPDATE practices SET enabled=1")
    db.commit()
    another = confirm()
    instruction("no_email", instruction("no_email"))
    assert call("advance", STAFF, another, dispatch=True) == "stopped"
    assert len(sent) == 7
    assert call("advance", STAFF, confirm(), dispatch=True) == "sent"
    assert len(sent) == 8 and sent[-1][:2] == ("email", EMAIL)
    db.execute("UPDATE practices SET enabled=0")
    db.commit()
    fresh = send("payment", "n")
    assert call("guest", fresh, "payment")["amount"] == 1275
    refused("guest", link, "payment")
    assert count("checkout") == count("paid") == 1 and count("access") == 0
    return fresh


def run():
    global db, pid
    db = connect()
    try:
        if sys.argv[1:] == ["withdraw-balance"]:
            db.lock()
            db.execute("UPDATE money SET eligible=0 WHERE id='n'")
            db.commit()
            return
        if sys.argv[1:] == ["renew-cancellation"]:
            visit = db.execute("SELECT patient,version FROM visits WHERE id='v'").fetchone()
            call("resolve_cancel", STAFF, visit["patient"], "v", version=visit["version"], approve=False)
            seed_pending_cancellation()
            return
        if sys.argv[1:] == ["restore-grant"]:
            frappe.set_user(bench.REGISTRAR)
            grant(False)
            grant(True)
            return
        if len(sys.argv) > 1:
            child(sys.argv[1])
        t026_store.install()
        pid = prepare()
        start = sequence()
        print("STEP registry grants, contacts, guest tasks and restrictions")
        print("STEP independent invitation decision on a repeatable read snapshot")
        contention = prelock_snapshot()
        invitations()
        guest_tasks()
        fresh = between_reads()
        before = sequence()
        assert before > start

        print("STEP new Frappe connection and audit readback")
        frappe.destroy()
        db = connect()
        assert sequence() == before
        frappe.set_user(bench.REGISTRAR)
        holds = privacy.list_holds(patients.get_patient(A, pid), actor())["items"]
        channels = sorted(x["channel"] for x in holds)
        assert channels == ["email", "text_message"] and all(x["role"] == "patient" for x in holds)
        assert not frappe.db.exists("Registry Contact Hold", {"practice": B})
        results = recovery(fresh)
        print("RESULT " + json.dumps(dict(
            prelock_snapshot=contention, frappe=frappe.__version__, staff_grant_restored_old_attempt_stopped=True,
            other_practice_refused=True, initial_holds=channels, initial_audit_delta=before - start,
            fresh_post_lift_invite_and_payment=True, between_reads_payment_retired=True,
            between_reads_invitation="stopped", anchor_verified_after_reconnect=True,
            aborted_delivery_withheld=True, memory_messages=len(sent), external_messages=0, accounts=0,
            opposite_channel_retained=True, registry_store="MariaDB", portal_store="MariaDB", **results,
        )))
    finally:
        frappe.db.rollback()
        frappe.destroy()


if __name__ == "__main__":
    run()
