"""T027. Run each transition against the same synthetic site in a new interpreter."""

import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from unittest import TestCase

from open_practice.patient_portal.workflows import Held
from synthetic_site import ALICE, START, STAFF, Site


CONTROL = ("HealthLinc", "synthetic-patient", "synthetic-carol")
PHASES = (
    "seed", "interrupt_disable", "check_still_on", "disable", "guest",
    "processor", "interrupt_enable", "check_still_off", "enable", "recover",
)
INTERRUPTED = 71


def require(condition, label):
    if not condition:
        raise AssertionError(label)


def digest(rows):
    return hashlib.sha256(json.dumps(rows, separators=(",", ":")).encode()).hexdigest()


def calendar(site, epoch, visit):
    lines = site.call("calendar", epoch, visit).decode().splitlines()
    require(sum(line.startswith("DTSTAMP:") for line in lines) == 1, "one export time")
    return digest([line for line in lines if not line.startswith("DTSTAMP:")])


def seed(site, state):
    # Add only a payable guest balance. No identity or enrollment for this patient.
    site.change("INSERT INTO money VALUES('b2','b',1275,'Visit share',1,1,1,1)")
    call = site.call
    epoch = site.enroll()
    actor = "birch-staff"
    invite = call("preview", actor, "c")[0]
    require(call("advance", actor, invite) == "confirmed", "second practice confirm")
    require(call("advance", actor, invite, dispatch=True) == "sent", "second practice send")
    proof = call("pending", CONTROL, site.sent[-1][2])
    call("activate", actor, "c", proof, verified_in_person=True)
    state["control"] = call("login", CONTROL)
    state["epoch"] = epoch
    state["visit"] = call("book", epoch, "original", "first")[1]
    state["guest_visit"] = call("staff_book", STAFF, "b", "office", "second")[1]
    state["calendar"] = calendar(site, epoch, state["visit"])
    require(call("document", epoch, "statement") == b"Statement USD 12.75", "initial document")
    for purpose, target in (("visit", state["guest_visit"]), ("payment", "b2")):
        call("issue", STAFF, "b", purpose, target)
        state[purpose + "_link"] = site.sent[-1][2]
    state["waiting"] = call("preview", "east-staff", "d")[0]
    require(call("advance", "east-staff", state["waiting"]) == "confirmed", "queued invite")


def rows(db, table):
    return [tuple(row) for row in db.execute("SELECT * FROM " + table + " ORDER BY rowid")]


def snapshot(site, state, enabled, *, check=False):
    # Compare the full ledger at process boundaries. Compare immutable rows and
    # every earlier audit event even across intentional guest and processor writes.
    with site.connection() as db:
        require(db.execute("PRAGMA integrity_check").fetchone()[0] == "ok", "site integrity")
        names = [r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")]
        data = {name: rows(db, name) for name in names}
        require(data["practices"] == [("A", enabled, "merchant-A"), ("B", 1, "merchant-B")],
                "practice status")
        require(sorted(r[1] for r in data["access"]) == ["a", "c"], "guest remains unenrolled")
        audit = data["audit"]
        prior = state.get("audit_size", 0)
        if prior:
            require(len(audit) >= prior and digest(audit[:prior]) == state["prefix"], "audit prefix")
        immutable = {key: data[key] for key in (
            "people", "grants", "access", "clinicians", "slots", "visits", "commands",
            "history", "cancellations", "links", "pending",
        )}
        immutable["bills"] = [r for r in data["money"] if r[0] != "b2"]
        immutable["issued"] = data["documents"][:3]
        immutable["used"] = data["invites"][:2]
        stable = digest(immutable)
        require(stable == state.setdefault("stable", stable), "existing records")
        ledger = digest({k: data[k] for k in sorted(data) if k != "practices"})
        if check:
            require(state["ledger"] == ledger, "process boundary changed records")
        else:
            state.update(prefix=digest(audit), audit_size=len(audit), ledger=ledger)
        return len(audit)


def toggle(site, before, interrupt):
    with site.connection() as db:
        db.execute("BEGIN IMMEDIATE")
        changed = db.execute("UPDATE practices SET enabled=? WHERE id=? AND enabled=?",
                             (1 - before, "A", before))
        require(changed.rowcount == 1, "exactly one practice")
        if interrupt:
            os._exit(INTERRUPTED)
        db.commit()


def held(site, *args):
    try:
        site.call(*args)
    except Held:
        return
    raise AssertionError("expected disabled state for " + args[0])


def blocked(site, state):
    epoch, visit = state["epoch"], state["visit"]
    operations = [
        ("login", ALICE), ("visits", epoch), ("calendar", epoch, visit),
        ("book", epoch, "off", "extra"), ("cancel", epoch, "off2", visit, 1),
        ("patient_ack", epoch, visit, "1/1"), ("balances", epoch),
        ("documents", epoch), ("document", epoch, "statement"),
        ("checkout", epoch, "a1", 1), ("preview", STAFF, "a"),
    ]
    for operation in operations:
        held(site, *operation)
    return len(operations)


def authorized(site, state):
    call = site.call
    epoch = call("login", ALICE)
    require([v["thread"] for v in call("visits", epoch)] == ["history", state["visit"]], "visits")
    require(calendar(site, epoch, state["visit"]) == state["calendar"], "calendar semantics")
    require(call("document", epoch, "statement") == b"Statement USD 12.75", "statement bytes")
    require([r["amount"] for r in call("balances", epoch)] == [1275], "own balance")


def run_phase(phase, root, state):
    if phase == "seed":
        site = Site(root)
        seed(site, state)
    else:
        site = Site(root, reopen=True)
        site.now = START + 60 * PHASES.index(phase)
    call = site.call
    on = int(phase in ("seed", "interrupt_disable", "check_still_on", "disable", "recover"))
    snapshot(site, state, on, check=phase != "seed")
    if phase.startswith("interrupt_"):
        toggle(site, on, True)
    if phase in ("disable", "enable"):
        toggle(site, on, False)
        on = 1 - on
        snapshot(site, state, on, check=True)
    require(call("login", CONTROL) == state["control"], "control login")
    require(call("visits", state["control"]) == [], "control unaffected")
    visit, pay = state["visit_link"], state["payment_link"]
    held_count = 0
    if not on:
        held_count = blocked(site, state)
        snapshot(site, state, on, check=True)
    if phase == "guest":
        require(call("advance", "east-staff", state["waiting"], dispatch=True) == "stopped",
                "stop pending delivery")
        require(not call("guest", visit, "visit")["done"], "new guest visit")
        require(call("guest_ack", visit) == "Acknowledged", "acknowledgment")
        require(site.count("checkout") == site.count("paid") == 0, "visit independent of billing")
        require(call("guest", pay, "payment")["amount"] == 1275, "guest balance")
        state["checkout"] = call("guest_checkout", pay)
        require(site.count("paid") == 0 and site.count("documents") == 3, "pending only")
    if phase == "processor":
        require(call("guest", visit, "visit")["done"], "guest completion retained")
        require(call("guest_ack", visit) == "Acknowledged", "guest retry")
        require(call("guest", pay, "payment")["pending"], "guest sees pending after restart")
        require(call("guest_checkout", pay) == state["checkout"], "same pending checkout")
        require(site.count("paid") == 0, "pending through restart")
        state["receipt"] = call("confirm_processor", **message(state))
    if phase in ("check_still_on", "recover"):
        authorized(site, state)
    if phase == "recover":
        require(call("confirm_processor", **message(state)) == state["receipt"], "same receipt")
        require(call("guest", visit, "visit")["done"], "guest task retained")
        settled = call("guest", pay, "payment")
        require(settled["amount"] == 0 and not settled["pending"], "paid guest balance")
        require(call("assist", STAFF, "b", state["guest_visit"], "1/1") == "Acknowledged",
                "staff retry")
        with site.connection() as db:
            require(rows(db, "acknowledgments") == [(state["guest_visit"], "1/1", "guest",
                    START + PHASES.index("guest") * 60)], "original actor retained")
            require(rows(db, "invites")[-1][6] == "stopped", "unsent invitation stays stopped")
            require(rows(db, "documents")[-1][:5] == (state["receipt"], "b2", 1, "Receipt",
                    "Paid USD 12.75"), "receipt linked to guest bill")
            require(rows(db, "paid")[0][:3] == (state["checkout"], "event", state["receipt"]),
                    "processor correlation")
            events = [r[1:] for r in rows(db, "audit")]
            for expected in [("guest", "b", "instructions", "completed"),
                             ("guest", "b", "checkout", "pending"),
                             ("processor", "b", "payment", "posted"),
                             ("east-staff", "d", "email", "stopped"),
                             ("east-staff", "d", "invitation", "stopped")]:
                require(events.count(expected) == 1, "unique audit event")
    if phase != "seed":
        require(not site.sent, "no new delivery")
    size = snapshot(site, state, on)
    state.setdefault("metrics", []).append(dict(
        phase=phase, enabled=on, audit=size, protected_held=held_count, control_available=True,
        **{k: site.count(k) for k in ("access", "visits", "acknowledgments", "checkout", "paid", "documents")}
    ))
    return state


def message(state):
    return dict(checkout=state["checkout"], account="merchant-A", amount=1275,
                currency="USD", event="event")


def exercise():
    state = {}
    with TemporaryDirectory() as root:
        for phase in PHASES:
            proc = subprocess.run([sys.executable, "-B", str(Path(__file__).resolve()), phase, root],
                                  input=json.dumps(state), capture_output=True, text=True, timeout=20)
            code = INTERRUPTED if phase.startswith("interrupt_") else 0
            require(proc.returncode == code, phase + " failed " + proc.stderr[-750:])
            if code == 0:
                state = json.loads(proc.stdout)
    metrics = state["metrics"]
    for item in metrics:
        after = item["phase"] in ("processor", "check_still_off", "enable", "recover")
        started = after or item["phase"] == "guest"
        require(item["access"] == 2 and item["visits"] == 3, "roster retained")
        require(item["acknowledgments"] == item["checkout"] == int(started), "one guest effect each")
        require(item["paid"] == int(after) and item["documents"] == 3 + int(after), "one payment")
    return metrics


class TestRecovery(TestCase):
    def test_scoped_recovery(self):
        self.assertEqual(len(exercise()), len(PHASES) - 2)


if __name__ == "__main__":
    if len(sys.argv) == 1:
        print(json.dumps(exercise()))
    else:
        print(json.dumps(run_phase(sys.argv[1], sys.argv[2], json.load(sys.stdin))))
