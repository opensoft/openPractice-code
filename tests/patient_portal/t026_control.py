"""Private fixture control channel. No HTTP endpoints and no live delivery."""

if not __debug__:
    raise SystemExit("Portal browser checks require Python assertions.")

from collections import Counter
import json
import os
import sys
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from cryptography.fernet import Fernet, InvalidToken
import frappe
import installed_recovery as f
import t026_store
from t026_host import _t026 as app
from open_practice.registry import guarantors


def billing_feed():
    """Expose the synthetic owner's current rows, or none during a feed outage."""
    frappe.db.sql_ddl("RENAME TABLE t026_money TO t026_owner_money")
    frappe.db.sql_ddl("CREATE TABLE t026_feed (available BIGINT PRIMARY KEY) ENGINE=InnoDB")
    frappe.db.sql_ddl("""
        CREATE VIEW t026_money AS SELECT * FROM t026_owner_money
            WHERE EXISTS (SELECT 1 FROM t026_feed WHERE available=1)""")
    f.db.lock()
    frappe.db.sql("INSERT INTO t026_feed VALUES (1)")
    f.db.execute("UPDATE money SET amount=8844, explanation='Restricted family share', "
                 "eligible=0, guest=0, readable=0 WHERE id='m'")
    f.db.execute("UPDATE money SET amount=1540 WHERE id='n'")
    current = f.scalar("SELECT version FROM money WHERE id='n'")
    restricted = f.scalar("SELECT version FROM money WHERE id='m'")
    f.db.execute("INSERT INTO documents VALUES('first','n',?,'Statement','Issued USD 15.40',?,1,1)",
                 (current, issued()))
    f.db.execute("INSERT INTO documents VALUES('family','n',?,'Family statement','Not for one patient',?,1,0)",
                 (current, issued()))
    f.db.execute("INSERT INTO documents VALUES('restricted','m',?,'Restricted statement','Family only',?,1,1)",
                 (restricted, issued()))
    f.db.commit()


def issued():
    return int(frappe.db.sql("SELECT UNIX_TIMESTAMP()")[0][0])


def revise_bill(*, restore_share=False):
    f.db.lock()
    assert f.count("checkout") == 0
    before = f.scalar("SELECT version FROM money WHERE id='n'")
    assert f.scalar("SELECT readable FROM money WHERE id='n'") == int(not restore_share)
    f.db.execute("UPDATE money SET amount=1275,readable=1,version=version+1 WHERE id='n' AND amount=1540")
    current = f.scalar("SELECT version FROM money WHERE id='n'")
    assert current == before + 1
    f.db.execute("UPDATE documents SET current=0 WHERE bill='n'")
    f.db.execute("INSERT INTO documents VALUES('corrected','n',?,'Statement','Corrected USD 12.75',?,1,1)",
                 (current, issued()))
    f.db.commit()


def verified_actor(account):
    if frappe.conf.get("t026_keycloak") == 1:
        from t026_host import portal_site

        return portal_site.login().provider._verified_subject(test_subjects[account]).actor
    subject = "test-person" if account == app.PATIENT else "second-person"
    return app.IDP._verified_subject(subject).actor


test_subjects = {}


def seed(account_free, *, claim=False, household=False):
    t026_store.install()
    use_keycloak = frappe.conf.get("t026_keycloak") == 1
    if not account_free:
        password = f.bench.read_password()
        for account in (app.PATIENT, app.SHARED):
            f.bench.seed_user(frappe, account, password)
    if use_keycloak:
        from pathlib import Path
        from open_practice import frappe_keycloak
        from t026_host import portal_site

        # Even on a site with no patient accounts the link issuer is a signed-in registrar.
        staff_only = account_free and frappe.conf.get("t026_native_staff") == 1
        if staff_only:
            assert not frappe.conf.get("open_practice_portal_sign_in")
            assert "open_practice_portal_keycloak" not in frappe.conf
            assert not Path("/tmp/t026-client").exists()
            issuer = frappe_keycloak.configuration()[1]
        else:
            login = portal_site.login()
            issuer = login.provider.issuer
        expected = {f.bench.REGISTRAR}
        if sys.argv[1:] == ["--native-staff"]:
            from open_practice.frappe_account_signup import _new_website_user

            assert frappe.conf.get("t026_native_staff") == 1 and portal_site.split_clients()
            assert frappe_keycloak.configuration()[:3] == (
                login.origin, issuer, "openpractice-t026-staff")
            admin = "synthetic.practice-admin@registry.test"
            _new_website_user(admin, "/new-practice", creator=True)
            f.bench.seed_user(frappe, portal_site.FACILITY, password)
            expected = {admin, app.PATIENT, portal_site.FACILITY}
        elif household:
            expected.update((app.PATIENT, app.SHARED, f.bench.RACE_REGISTRAR))
        elif not account_free:
            f.bench.seed_user(frappe, portal_site.FACILITY, password)
            expected.update((app.PATIENT, app.SHARED, portal_site.FACILITY, "synthetic.other-registrar@registry.test"))
        path = Path("/tmp/t026-subjects")
        subjects = json.loads(path.read_text())
        path.unlink()
        assert set(subjects) == expected and len(set(subjects.values())) == len(expected)
        test_subjects.clear()
        test_subjects.update(subjects)
        for local_user, subject in subjects.items():
            frappe_keycloak._bind(local_user, issuer, subject)
    if use_keycloak or not account_free:
        frappe.db.commit()
    for sql in (
        "t026_inbox(id BIGINT AUTO_INCREMENT PRIMARY KEY, channel VARCHAR(20), payload TEXT)",
        "t026_handoff(invitation VARCHAR(150) PRIMARY KEY, sealed TEXT NOT NULL)",
        "t026_clock(frozen BIGINT PRIMARY KEY)",
        "t026_views(handle VARCHAR(64) PRIMARY KEY, body TEXT, expires BIGINT)",
    ):
        frappe.db.sql_ddl("CREATE TABLE " + sql + " ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_nopad_bin")
    # Keep the temporary handoff only while its specific invitation is live.
    frappe.db.sql_ddl("""
        CREATE TRIGGER t026_retire_handoff BEFORE UPDATE ON t026_invites FOR EACH ROW
        BEGIN
          IF OLD.assisted=1 AND OLD.state='sent' AND NEW.state!='sent' THEN
            DELETE FROM t026_handoff WHERE invitation=OLD.id;
          END IF;
        END""")
    with os.fdopen(os.open(app.KEY, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as out:
        out.write(Fernet.generate_key())
    if claim:
        # Assign the synthetic biller's roles before starting any HTTP sessions.
        frappe.get_doc("User", f.bench.REGISTRAR).add_roles(
            "OpenPractice Test Biller", "OpenPractice Billing Evidence")
        frappe.db.commit()
    if household:
        # Separate verifier and registrar on this disposable site's single office.
        for binding, permission in ((f.bench.RACE_BINDING, "patient.read"),
                                    (f.bench.RACE_BINDING, "patient.identity.verify"),
                                    (f.STAFF, "patient.guarantor.update")):
            f.bench.insert_fixture(frappe, "Registry Staff Grant", "t026-" + permission,
                                   roster_binding=binding, role=f.bench.ROLE, capability=permission,
                                   office=f.OFF, active=1)
    f.bench.seed_clinician(frappe, f.A)
    f.bench.insert_fixture(
        frappe, "Registry Staff Grant", "t026-schedule", roster_binding=f.STAFF,
        role=f.bench.ROLE, capability="session.schedule", office=f.OFF, active=1,
    )
    frappe.db.set_value("OpenPractice Practice Setup", f.bench.FUTURE_SETUP, {
        "connection_status": "Company connected", "openhr_site": f.bench.SCOPE_SITE,
        "openhr_company": "Synthetic portal company", "legal_entity_name": "Synthetic Portal Practice",
        "office_name": "Portal test office",
    })
    frappe.db.set_value("Registry Practice", f.A, {
        "setup_source": f.bench.FUTURE_SETUP, "primary_office": f.OFF, "time_zone": "America/Denver",
    })
    f.bench.insert_fixture(frappe, "Registry Session Location", "t026-clinic", office=f.OFF, facility="clinic")
    assert frappe.conf.get("open_practice_portal_schedule") == f.A
    f.bench.insert_fixture(frappe, "Registry Session Location", "t026-alf", office=f.OFF,
                           alf_key="synthetic-north", alf_label="North ALF", alf_address="1 Synthetic Way",
                           alf_contract_status="unknown", alf_revision=1)
    if frappe.conf.get("open_practice_portal_native_staff") == 1:
        from open_practice.frappe_account_signup import ACCESS, _digest
        from open_practice.frappe_practice_onboarding import ROLE as ADMIN_ROLE

        assert use_keycloak and portal_site.split_clients() and frappe.conf.get("t026_native_staff") == 1
        assert frappe_keycloak.staff_sso_required()
        # Existing named practice members have independent roster bindings and office grants.
        # The second verifier still cannot issue an invitation by virtue of signing in.
        members = [f.bench.REGISTRAR]
        other_setup = "t026-other-practice-setup"
        if household:
            members.append(f.bench.RACE_REGISTRAR)
        elif sys.argv[1:] in ([], ["--patient-first"]):
            # The installed companion flag is consumed by the bridge. The other
            # registrar can sign in and open B, while A must still deny access.
            assert not frappe.db.get_value("Registry Practice", f.B, "setup_source")
            other_admin = "synthetic.other-setup@registry.test"
            f.bench.seed_user(frappe, other_admin, password, role=f.bench.SETUP_ROLE)
            f.bench.insert_fixture(
                frappe, "OpenPractice Practice Setup", other_setup,
                practice_admin=other_admin, office_name="Other test office",
                office_address=f.bench.SCOPE_ADDRESS, legal_entity_name="Synthetic Other Practice",
                practice_type="Group", request_id=other_setup + "-request",
            )
            # Match practice A's pre-existing registry fixture. Inserting an
            # already connected setup would provision a third practice.
            frappe.db.set_value("OpenPractice Practice Setup", other_setup, {
                "connection_status": "Company connected", "openhr_site": f.bench.SCOPE_SITE,
                "openhr_company": "Synthetic other portal company",
            })
            frappe.db.set_value("Registry Practice", f.B, {
                "setup_source": other_setup, "primary_office": f.bench.OFFICE_B, "time_zone": "America/Denver",
            })
            assert frappe.db.get_value("Registry Practice", {"setup_source": other_setup}, "name") == f.B
            members.append(f.bench.OTHER_REGISTRAR)
        for member in members:
            assert member in expected and ADMIN_ROLE not in frappe.get_roles(member)
            practice = other_setup if member == f.bench.OTHER_REGISTRAR else f.bench.FUTURE_SETUP
            key = _digest(f"{practice}\n{member}")
            frappe.get_doc({"doctype": ACCESS, "practice": practice, "email": member, "member": member}).insert(
                ignore_permissions=True, set_name=key,
            )
            assert frappe.db.get_value(ACCESS, key, "member") == member
    f.pid = f.prepare(with_visit=False, claim=claim)
    billing_feed()
    f.db.lock()
    if account_free:
        f.db.execute("UPDATE practices SET enabled=0")
    f.other = f.patients.create_patient(f.A, f.OFF, f.patients.parse_registration(dict(
        legal_name={"single": "Synthetic Second Guest"},
        birth_date="1993-02-03", administrative_sex="unknown",
    )))["patient_id"]
    f.db.commit()
    f.db.lock()
    for capability in ("verify", "revoke", "schedule", "assist"):
        f.db.execute("INSERT INTO grants VALUES(?,?,?,?)", (f.STAFF, f.A, f.OFF, capability))
    f.db.execute("INSERT INTO clinicians VALUES(?,'Synthetic Visit Clinician',1,1,1)", (f.A,))
    day = datetime.now(ZoneInfo("America/Denver")) + timedelta(days=2)
    if claim:
        # Same service date as the synthetic Colorado billing examples.
        day = datetime(2026, 11, 24, 7, tzinfo=ZoneInfo("America/Denver"))
        frappe.db.sql("INSERT INTO t026_clock VALUES (%s)", (int(day.timestamp()),))
    f.day = day.date().isoformat()
    for key, hour in (("s", 9), ("next", 10), ("move", 11), ("noon", 12), ("later", 13)):
        start = int(day.replace(hour=hour, minute=0, second=0, microsecond=0).timestamp())
        f.db.execute("INSERT INTO slots VALUES(?,?,?,'Synthetic Visit Clinician','Demo clinic',"
                     "?,?,'America/Denver',1,1,?,'Check in',1)", (key, f.A, f.OFF, start, start + 900, start - 600))
    f.db.commit()
    frappe.set_user(f.bench.REGISTRAR)
    return f.sequence()


# Keep the business audit separate from the registry anchor and HTTP status log.
# The private controller releases only known labels and counts.
AUDIT_RESULTS = {
    "staff": {
        "email": {"preview", "confirmed", "sent", "stopped"},
        "assisted": {"preview", "confirmed", "sent", "stopped"},
        "invitation": {"revoked", "stopped"}, "access": {"revoked"},
        "identity": {"verified"}, "cancel": {"cancelled", "declined"},
        "guest_visit": {"held", "issued", "contact_changed", "revoked"},
        "guest_payment": {"held", "issued", "contact_changed", "revoked"},
        "instructions": {"completed"},
    },
    "patient": {
        "identity": {"pending"}, "appointment": {"confirmed"}, "cancel": {"pending"},
        "checkout": {"pending"},
        "instructions": {"completed"},
        "document": {"Statement", "Receipt"}, "calendar": {"download"},
    },
    "schedule": {"appointment": {"linked"}, "cancel": {"superseded"}},
    "guest": {
        "visit": {"read"}, "payment": {"read"}, "instructions": {"completed"}, "checkout": {"pending"},
    },
    "processor": {"payment": {"posted"}},
}


def household_projection():
    """Model the billing owner's projections only after the real relationship is current."""
    f.db.lock()
    patient = f.patients.get_patient(f.A, f.pid)
    spouse = f.patients.get_patient(f.A, f.other)
    assignment, = guarantors.timeline(patient)
    assert guarantors.effective(patient, [assignment], f.v1._practice_day(f.A)) == assignment
    assert assignment["relationship"] == "spouse" and assignment["party_id"] == spouse["party_id"]
    assert patient["party_id"] != spouse["party_id"]
    assert frappe.db.get_value(guarantors.ACCOUNT, assignment["account_ref"], "party") == spouse["party_id"]
    # No patient-authorized amount on the first record. A genuine zero on the second.
    f.db.execute("UPDATE money SET readable=0 WHERE id='n'")
    f.db.execute("INSERT INTO money VALUES('own',?,0,'Personal account',1,1,0,0)", (f.other,))
    f.db.execute("INSERT INTO documents VALUES('own-statement','own',1,'Statement','Own USD 0.00',?,1,1)",
                 (issued(),))
    f.db.commit()


def audit_counts(rows, state):
    person, = f.db.execute("SELECT practice,office FROM people WHERE id=?", (f.pid,))
    assert (person["practice"], person["office"]) == (f.A, f.OFF)
    # The expiry exercise advances only the portal clock. SQL triggers use database time.
    now = max(app.portal_time(), frappe.db.sql("SELECT UNIX_TIMESTAMP()")[0][0])
    detail, counts = Counter(), Counter()
    for row in rows:
        assert f.pid != f.other
        if row["patient"] != f.pid:
            assert state["household"] and row["patient"] == f.other
            assert row["action"] in ("email", "identity", "access", "document")
        assert type(row["at"]) is int and state["started"] <= row["at"] <= now
        actor = row["actor"]
        if state["household"] and actor == f.bench.RACE_BINDING:
            assert (row["patient"], row["action"]) in ((f.other, "email"), (f.pid, "identity"))
            actor = "staff"
        elif actor == f.STAFF:
            actor = "staff"
        else:
            assert actor in ("patient", "guest", "schedule", "processor")
        action, outcome = row["action"], row["outcome"]
        assert outcome in AUDIT_RESULTS[actor].get(action, ())
        counts[f"{actor}.{action}.{outcome}"] += 1
        detail[tuple(row[k] for k in ("at", "actor", "patient", "action", "outcome"))] += 1
    assert not state.get("prior", Counter()) - detail
    state["prior"] = detail
    return dict(counts)


def verified_disclosures(state, business):
    """Check the anchored journal in this separate process, returning counts only."""
    sequence = f.audit.verify_practice(f.A)
    rows = f.audit._event_rows(f.A)
    assert len(rows) == sequence
    links = {ref: purpose for ref, purpose in frappe.db.sql(
        "SELECT id, purpose FROM t026_links WHERE patient=%s", (f.pid,))}
    # Keep only pseudonyms in memory to recognize older, now revoked activations.
    activations = state.setdefault("activations", {})
    for epoch, person, subject in frappe.db.sql("SELECT epoch, patient, subject FROM t026_access"):
        expected = {verified_actor(app.PATIENT): f.pid}
        if state["household"]:
            expected[verified_actor(app.SHARED)] = f.other
        assert expected[subject] == person
        assert activations.setdefault(app.digest("activation:" + epoch), person) == person
    second = Counter()
    counts, requests, viewers = Counter(), set(), set()
    now = datetime.now(timezone.utc)
    for row in rows:
        event = json.loads(row["metadata"])
        action = event["action"]
        if event["source"] != "patient_portal":
            assert not action.startswith("portal_")
            continue
        assert event["practice_id"] == f.A and event["office_id"] == f.OFF
        expected = [f.pid]
        if action == "portal_staff_list" and event["sequence"] > state.get("shared_after", sequence):
            expected = sorted([f.pid, f.other])
        assert event["reason_code"] == "prepared"
        assert not event["values"] and event["request_id"] not in requests
        assert state["opened"] <= datetime.fromisoformat(event["occurred_at"]) <= now
        requests.add(event["request_id"])
        actor, role = event["actor_id"], event["role"]
        if role == "portal_patient":
            expected = [activations[actor]]
            if expected == [f.other]:
                assert state["household"] and action in ("portal_record", "portal_statement")
                second[action] += 1
            assert action in ("portal_record", "portal_statement", "portal_receipt", "portal_calendar")
        elif role == "portal_facility":
            from t026_host import portal_site

            assert action == "portal_facility_roster"
            assert actor == app.digest("membership:" + verified_actor(portal_site.FACILITY))
            expected = ["north"]
        elif role == "portal_guest":
            assert actor in links and action == "portal_guest_" + links[actor]
        elif state["household"] and action == "portal_verification":
            assert (actor, role) == (f.bench.RACE_BINDING, f.bench.ROLE)
            assert event["sequence"] <= state.get("shared_after", sequence)
        elif state["household"] and action == "portal_invitation" and event["subjects"] == [f.other]:
            assert role == f.bench.ROLE and actor in (f.STAFF, f.bench.RACE_BINDING)
            expected = [f.other]
            second["issuer" if actor == f.bench.RACE_BINDING else "observer"] += 1
        else:
            assert (actor, role) == (f.STAFF, f.bench.ROLE)
            assert action in ("portal_staff_list", "portal_staff_detail", "portal_invitation")
            if state["household"] and action == "portal_staff_detail" and event["subjects"] == [f.other]:
                expected = [f.other]
                second[action] += 1
        assert sorted(event["subjects"]) == expected
        viewers.add((role, actor))
        counts[action] += 1
    for action, key in (("statement", "document.Statement"), ("receipt", "document.Receipt"),
                        ("calendar", "calendar.download")):
        assert counts["portal_" + action] == business.get("patient." + key, 0)
    result = dict(anchor=sequence, disclosures=dict(counts), viewers=dict(Counter(role for role, _ in viewers)))
    if state["household"]:
        result["second_views"] = dict(second)
        if state.get("assigned"):
            events = [json.loads(row["metadata"]) for row in rows]
            proof, = [e for e in events if e["action"] == "verify_guarantor_assignment" and f.pid in e["subjects"]]
            change, = [e for e in events if e["action"] == "change_patient_fact" and f.pid in e["subjects"]]
            assert proof["actor_id"] == f.bench.RACE_BINDING != f.STAFF == change["actor_id"]
            assert proof["sequence"] < change["sequence"]
            assert len(proof["subjects"]) == 3 and set(proof["subjects"]) <= set(change["subjects"])
            result["verified_assignment"] = True
    return result


def snapshot(state):
    audit = f.db.execute("SELECT * FROM audit").fetchall()
    assert not any(marker in repr(audit) for marker in
                   (f.EMAIL, f.SMS, app.PATIENT, app.SHARED, "test-person", "second-person"))
    attempts = [row for row in audit if row["action"] in ("email", "assisted")]
    for row in attempts:
        expected = f.bench.RACE_BINDING if state["household"] and row["patient"] == f.other else f.STAFF
        assert row["actor"] == expected and row["at"] > 0
    result = {table: f.count(table) for table in
              ("visits", "cancellations", "checkout", "paid", "documents", "acknowledgments", "access", "pending")}
    rows = frappe.db.sql("""
        SELECT d.name, d.slot, d.stage, d.day, d.events, v.state, v.id
          FROM `tabOpenPractice Desk Appointment` d
     LEFT JOIN t026_visits v ON v.appointment=d.name AND v.patient=d.registry_patient
         WHERE d.registry_practice=%s AND d.registry_office=%s AND d.registry_patient=%s
           AND d.registry_provider=%s AND d.location='clinic' AND d.mode='in-person'
      ORDER BY d.slot""", (f.A, f.OFF, f.pid, f.bench.RENDERER))
    others = frappe.db.sql("""
        SELECT slot, stage, name FROM `tabOpenPractice Desk Appointment`
         WHERE registry_practice=%s AND registry_office=%s AND registry_patient=%s
           AND registry_provider=%s AND location='t026-alf' AND mode='telemedicine' AND day=%s
      ORDER BY slot""", (f.A, f.OFF, f.other, f.bench.RENDERER, f.day))
    assert all(str(row[3]) == f.day for row in rows)
    assert len(rows) + len(others) == frappe.db.count("OpenPractice Desk Appointment", {"registry_practice": f.A})
    assert all(json.loads(events)[-1]["stage"] == stage for _, _, stage, _, events, _, _ in rows)
    assert sum(bool(key) for *_, key in rows) == result["visits"]
    result.update(
        sent_email=sum(row["action"] == "email" and row["outcome"] == "sent" for row in attempts),
        in_person=sum(row["action"] == "assisted" and row["outcome"] == "sent" for row in attempts),
        waiting=frappe.db.sql(
            "SELECT COUNT(*) FROM t026_handoff h JOIN t026_invites i ON i.id=h.invitation "
            "WHERE i.assisted=1 AND i.state='sent' AND i.expires>%s", (app.portal_time(),),
        )[0][0],
        stopped=sum(row["outcome"] == "stopped" for row in attempts),
        revoked=sum(row["actor"] == f.STAFF and row["patient"] == f.pid and row["action"] == "invitation"
                    and row["outcome"] == "revoked" for row in audit),
        verified=sum(row["action"] == "identity"
                     and row["outcome"] == "verified" for row in audit),
        day=f.day, history=f.count("history"),
        no_fee=f.scalar("SELECT COUNT(*) FROM cancellations WHERE disposition='no_fee' AND reason='approved'"),
        by_guest=f.scalar("SELECT COUNT(*) FROM acknowledgments WHERE actor='guest'"),
        receipts=f.scalar("SELECT COUNT(*) FROM documents WHERE kind='Receipt'"),
        issued={key: app.digest(json.dumps([version, body, issued_at])) for key, version, body, issued_at
                in frappe.db.sql("SELECT id,version,body,issued FROM t026_documents WHERE kind='Statement'")},
        reads=sum(row["action"] == "document" for row in audit),
        linked=sum(row["outcome"] == "linked" for row in audit),
        other=[[slot, stage, app.digest(name)] for slot, stage, name in others],
        desk=[[slot, stage, status, app.digest(ref), app.digest(key) if key else None]
              for ref, slot, stage, _, _, status, key in rows],
        inbox=frappe.db.sql("SELECT COUNT(*) FROM t026_inbox")[0][0],
        unread=frappe.db.sql("SELECT COUNT(*) FROM t026_inbox WHERE payload IS NOT NULL")[0][0],
        holds=frappe.db.count("Registry Contact Hold", {"practice": f.A}),
        held=sum(row["outcome"] == "held" for row in audit),
        posted=sum(row["outcome"] == "posted" for row in audit),
        completed=sum(row["outcome"] == "completed" for row in audit),
        invite_audit={channel: {outcome: sum(
            row["action"] == channel and row["outcome"] == outcome for row in attempts)
            for outcome in ("preview", "confirmed", "sent", "stopped")} for channel in ("email", "assisted")},
        rows=len(audit), audit_counts=audit_counts(audit, state),
    )
    if state["household"]:
        result["second_issuer"] = dict(Counter(row["outcome"] for row in attempts
                                                if row["actor"] == f.bench.RACE_BINDING))
        proofs = [(row["patient"], row["actor"]) for row in audit
                  if row["action"] == "identity" and row["outcome"] == "verified"]
        expected = [(f.pid, f.bench.RACE_BINDING), (f.other, f.STAFF)]
        assert len(proofs) <= 2 and set(proofs) == set(expected[:len(proofs)])
        result["independent_proofs"] = len(proofs)
        if result["access"] == 2:
            assert len(proofs) == 2
    if "mail" in state:
        delivered = len(state["mail"].messages())
        visits = result["audit_counts"].get("staff.guest_visit.issued", 0)
        payments = result["audit_counts"].get("staff.guest_payment.issued", 0)
        assert delivered == result["sent_email"] + visits
        assert result["inbox"] == delivered + payments
        result["mailpit"] = dict(messages=delivered, reads=state["reads"])
        result["guest_delivery"] = dict(visit_emails=visits, payment_texts=payments, text_reads=state["text_reads"])
    result.update(verified_disclosures(state, result["audit_counts"]))
    assert not frappe.db.exists("Registry Contact Hold", {"practice": f.B})
    if state["account_free"]:
        assert not any(frappe.db.exists("User", user) for user in (app.PATIENT, app.SHARED))
        assert not f.count("invites") and not result["access"] and not result["pending"]
        assert f.scalar("SELECT enabled FROM practices") == 0
        result["account_free"] = True
        result["assisted"] = f.db.execute("SELECT COUNT(*) FROM acknowledgments WHERE actor=?",
                                          (f.STAFF,)).fetchone()[0]
    return result


def claim_control(action, state):
    """Synthetic only. The browser receives status and digests, never claim bytes."""
    from base64 import b64encode
    from hashlib import sha256
    from time import sleep
    from unittest.mock import patch
    from claimlab.x837p import parse
    from open_practice.mock_openchart import registry_flu_encounter_reference
    from open_practice.open_practice.doctype.openpractice_claim_batch import openpractice_claim_batch as claims
    from open_practice.tests.test_billing import FLU_SETTINGS, SYNTHETIC_ROSTER_MBI
    from open_practice.tests.test_novitas_ack import response_277, response_999

    bench = f.bench
    bench.require_disposable_site(frappe)
    assert state["claim"] and "ehr_exchange" not in frappe.conf
    assert frappe.conf.get("open_practice_practicelab") == 1 and f.A == bench.PRACTICE_A
    subscriber = "BILLING-TEST-000001"
    rows = frappe.db.sql("""
        SELECT name, slot, stage, registry_provider, location, mode
        FROM `tabOpenPractice Desk Appointment`
        WHERE registry_practice=%s AND registry_office=%s AND registry_patient=%s AND day=%s
        ORDER BY slot""", (f.A, f.OFF, f.pid, f.day))
    previous, current = rows
    assert tuple(previous[1:3]) == ("10:00", "cancelled") and current[1] == "11:00"
    assert all(tuple(r[3:]) == (bench.RENDERER, "clinic", "in-person") for r in rows)
    visit = current[0]
    encounter = registry_flu_encounter_reference(visit, f.day, "11:00", subscriber)
    case_type = "OpenPractice Billing Case"
    batch_type = "OpenPractice Claim Batch"
    assert not frappe.db.exists(case_type, {"source_appointment": previous[0]})

    if action == "claim-hold":
        assert current[2] == "scheduled" and not frappe.db.count(case_type)
        frappe.set_user("Administrator")
        config, path, _, _ = bench.configure_novitas_fixture(
            frappe, f.A, {subscriber: f.pid},
            renderer_rules=[bench.synthetic_renderer_rule(f.A, f.OFF, location_id="clinic")],
        )
        state["config"], state["path"] = config, path
        settings = json.loads(path.read_bytes())
        assert settings["open_practice_novitas_test"] == 1
        bench.write_bench_site_config(path, json.dumps({
            **settings, "open_practice_mock_unsigned_encounters": [encounter],
        }).encode())
        with patch.dict(frappe.conf, config):
            edi = frappe.get_single("OpenPractice EDI Settings")
            edi.update({**FLU_SETTINGS, "first_interchange_control": 750001, "last_interchange_control": None})
            edi.save()
        frappe.db.commit()
        frappe.set_user(bench.REGISTRAR)
        # Each Frappe 16 HTTP worker may cache its site settings for 60 seconds.
        sleep(62)
        return [previous[0], visit]

    assert current[2] == "wrapped"
    if action == "claim-final":
        assert not frappe.db.count(case_type) and not frappe.db.count(batch_type)
        path = state["path"]
        inputs = json.loads(path.read_bytes())
        assert inputs.pop("open_practice_mock_unsigned_encounters") == [encounter]
        bench.write_bench_site_config(path, json.dumps(inputs).encode())
        frappe.db.rollback()
        sleep(62)
        return True

    frappe.set_user(bench.REGISTRAR)
    assert frappe.db.count(case_type) == 1
    with patch.dict(frappe.conf, state["config"]):
        name = frappe.db.get_value(case_type, {"source_appointment": visit}, "name")
        case = frappe.get_doc(case_type, name)
        assert case.source_appointment == visit and case.chart_encounter_ref == encounter
        assert str(case.service_date) == f.day and case.subscriber_ref == subscriber
        if action == "claim-freeze":
            assert case.docstatus == 0 and not case.claim_batch and not frappe.db.count(batch_type)
            case.place_of_service, case.coverage_verified = "60", 1
            case.save().submit()
            batch = frappe.get_doc(doctype=batch_type, billing_cases=[{"billing_case": name}]).insert()
            batch.submit()
            assert batch.claim_count == 1 and batch.phi_snapshot_ref and batch.file_sha256
            assert frappe.db.get_value("OpenPractice Claim PHI Snapshot", batch.phi_snapshot_ref,
                                       "submission") == batch.name
            claims.download_837p(batch.name)
            payload = frappe.local.response["filecontent"]
            digest = sha256(payload).hexdigest()
            assert batch.file_sha256 == digest
            segments = parse(payload.decode("ascii"))
            assert segments[0][15] == "T" and segments[0][7:9] == ["27", "04112          "]
            assert [r[1] for r in segments if r[0] == "CLM"] == [name]
            assert [r[1] for r in segments if r[0] == "SV1"] == ["HC:G0008"]
            assert [r[1] for r in segments if r[0] == "HI"] == ["ABK:Z23"]
            assert b"NM1*85*2*MEDS RX INC*" in payload
            assert b"NM1*82*1*CLINICIAN*TEST****XX*9000000023~" in payload
            bench.check_colorado_subscribers(segments, {name: ("ROSTERTEST", SYNTHETIC_ROSTER_MBI)})
            # A simulation reference only. No upload or payer connection.
            batch.portal_reference = "SYNTHETIC-PORTAL-REBOOK"
            batch.save()
            reports = (response_999(payload), response_277(payload, summary_counts=True))
            for kind, body in zip(("999", "277CA"), reports, strict=True):
                value = b64encode(body).decode("ascii")
                ack = claims.record_novitas_acknowledgment(batch.name, value)
                assert ack["kind"] == kind and ack["status"] == "Accepted"
                assert ack["report_sha256"] == sha256(body).hexdigest()
                assert ack == claims.record_novitas_acknowledgment(batch.name, value)
                if kind == "999":
                    assert ack["portal_result"] == "Awaiting acknowledgments"
            state["submission"] = (batch.name, digest, batch.phi_snapshot_ref)
            frappe.db.commit()
            return app.digest(name)

        assert action == "claim-readback"
        batch_id, digest, snapshot_id = state["submission"]
        assert case.claim_batch == batch_id and frappe.db.count(batch_type) == 1
        batch = frappe.get_doc(batch_type, batch_id)
        assert batch.file_sha256 == batch.upload_file_sha256 == digest and batch.phi_snapshot_ref == snapshot_id
        assert batch.file_ack == batch.claim_ack == batch.portal_result == "Accepted"
        assert frappe.db.count("OpenPractice Claim Acknowledgment", {
            "submission": batch_id, "outbound_sha256": digest, "portal_reference": batch.portal_reference,
        }) == 2
        assert frappe.db.count("OpenPractice Claim PHI Snapshot", {"submission": batch_id}) == 1
        claims.download_837p(batch_id)
        assert sha256(frappe.local.response["filecontent"]).hexdigest() == digest
        outcome = claims.claim_results(batch_id)
        item, = outcome["claims"]
        assert item["case"] == name and item["status"] == "Accepted"
        frappe.db.commit()
        return dict(anchor=f.sequence(), frozen_sha256=digest, cases=1, batches=1, snapshots=1, reports=2,
                    file_ack=batch.file_ack, claim_ack=item["status"], simulated=True, uploads=0)




def set_idle_window(expiry):
    """Reuse the registry fixture's policy setter only on its disposable site."""
    f.bench.require_disposable_site(frappe)
    user = frappe.session.user
    try:
        frappe.set_user("Administrator")
        f.bench.set_disposable_idle_expiry(frappe, expiry)
    finally:
        frappe.set_user(user)


def take_handoff(patient):
    """Release one current assisted invitation to the named fixture recipient only."""
    f.db.lock()
    rows = frappe.db.sql(
        "SELECT h.invitation,h.sealed,i.secret FROM t026_handoff h JOIN t026_invites i ON i.id=h.invitation "
        "JOIN t026_people p ON p.id=i.patient JOIN t026_practices s ON s.id=p.practice "
        "WHERE i.patient=%s AND i.actor=%s AND p.practice=%s AND p.office=%s AND p.active=1 AND s.enabled=1 "
        "AND i.assisted=1 AND i.state='sent' AND i.expires>%s FOR UPDATE",
        (patient, f.STAFF, f.A, f.OFF, app.portal_time()),
    )
    if len(rows) != 1:
        return None
    invitation, body, expected = rows[0]
    try:
        staff = f.actor()
        live = f.patients.get_patient(f.A, patient)
        if not (staff.roster_id == f.STAFF and live["active"] and live["patient_id"] == patient
                and live["practice_id"] == f.A and live["office_id"] == f.OFF):
            return None
        code = app.cipher().decrypt(body.encode(), ttl=600).decode()
    except (InvalidToken, app.RegistryAccessDenied, f.patients.PatientNotFound):
        return None
    if not code or app.digest(code) != expected:
        return None
    frappe.db.sql("DELETE FROM t026_handoff WHERE invitation=%s", (invitation,))
    f.db.commit()
    return code


def control(action, state):
    if action == "idle-seconds" and sys.argv[1:] in (["--idle"], ["--idle-default"]):
        from frappe.sessions import get_expiry_in_seconds

        return get_expiry_in_seconds()
    if state["claim"] and action in ("claim-hold", "claim-final", "claim-freeze", "claim-readback"):
        return claim_control(action, state)
    if state["household"] and action in ("grant-verifier", "withdraw-verifier"):
        f.db.lock()
        args = (f.bench.RACE_BINDING, f.A, f.OFF)
        if action == "grant-verifier":
            f.db.execute("INSERT INTO grants VALUES(?,?,?,'verify')", args)
        else:
            removed = f.db.execute("DELETE FROM grants WHERE actor=? AND practice=? AND office=? "
                                   "AND capability='verify'", args)
            assert removed.rowcount == 1
        f.db.commit()
        return True
    if state["household"] and action in ("grant-issuer", "withdraw-issuer"):
        # Patient read and guarantor verification alone give no invitation authority.
        f.db.lock()
        binding = f.bench.RACE_BINDING
        if action == "grant-issuer":
            f.bench.insert_fixture(frappe, "Registry Staff Grant", "t026-second-communication",
                                   roster_binding=binding, role=f.bench.ROLE,
                                   capability=f.privacy.RESOLVE_CAPABILITY, office=f.OFF, active=1)
            f.db.execute("INSERT INTO grants VALUES(?,?,?,'invite')", (binding, f.A, f.OFF))
        else:
            changed = f.db.execute("DELETE FROM grants WHERE actor=? AND practice=? AND office=? "
                                   "AND capability='invite'", (binding, f.A, f.OFF))
            assert changed.rowcount == 1
            frappe.db.set_value("Registry Staff Grant", "t026-second-communication", "active", 0)
        f.db.commit()
        return True
    if action in ("grant-facility", "withdraw-facility"):
        from t026_host import portal_site

        assert frappe.conf.get("t026_keycloak") == 1 and not state["account_free"]
        f.db.lock()
        args = (verified_actor(portal_site.FACILITY), f.A, f.OFF, "roster:t026-alf")
        if action == "grant-facility":
            f.db.execute("INSERT INTO grants VALUES(?,?,?,?)", args)
        else:
            change = f.db.execute("DELETE FROM grants WHERE actor=? AND practice=? AND office=? AND capability=?", args)
            assert change.rowcount == 1
        f.db.commit()
        return True
    if action == "booking":
        return [f.A, f.OFF, f.pid, f.other, f.day, f.bench.RENDERER]
    if action in ("hold-view", "view-count"):
        assert sys.argv[1:] == ["--delivery-timeout"] and frappe.conf.get("t026_keycloak") == 1
        if action == "hold-view":
            with app.FAULT.open("x") as file:
                file.write(action)
        else:
            assert not app.FAULT.exists()
        return frappe.db.sql("SELECT COUNT(*) FROM t026_views")[0][0]
    if action in ("before", "after", "delivery-timeout"):
        with app.FAULT.open("x") as file:
            file.write(action)
    elif action in ("email", "visit", "payment"):
        f.db.lock()
        rows = frappe.db.sql("SELECT id,channel,payload FROM t026_inbox WHERE payload IS NOT NULL FOR UPDATE")
        assert len(rows) == 1 and rows[0][1] == action
        index, medium, body = rows[0]
        channel, value = json.loads(app.cipher().decrypt(body.encode(), ttl=600))
        assert channel == medium and value not in body
        link = None
        if "mail" in state:
            if medium == "payment":
                link, value = state["mail"].read_guest_message(medium, value)
                state["text_reads"] += 1
            else:
                link, received = state["mail"].receive(index, medium)
                assert received == value
                value = received
                state["reads"] += 1
        state["delivery"] = index
        return [index, value, link] if link else [index, value]
    elif action == "received":
        f.db.lock()
        frappe.db.sql("UPDATE t026_inbox SET payload=NULL WHERE id=%s", (state.pop("delivery"),))
        f.db.commit()
    elif action == "shared":
        f.db.lock()
        other = f.patients.get_patient(f.A, f.other)
        assert f.pid != f.other
        f.contacts.change(other, fact_kind="email", action="create",
                          effective_on=f.v1._practice_day(f.A), values={"address": f.EMAIL})
        f.db.execute("INSERT INTO people VALUES(?,?,?,'Second guest',1,NULL,NULL,1,1)",
                     (f.other, f.A, f.OFF))
        f.db.commit()
        state["shared_after"] = f.sequence()
    elif state["household"] and action == "household-billing":
        household_projection()
        state["assigned"] = True
    elif state["household"] and action == "patient-share":
        assert state["assigned"]
        revise_bill(restore_share=True)
    elif action == "hand":
        return take_handoff(f.pid)
    elif action == "freeze":
        f.db.lock()
        state["start"] = issued()
        frappe.db.sql("INSERT INTO t026_clock VALUES (%s)", (state["start"],))
        f.db.commit()
    elif action in ("last-second", "expire"):
        f.db.lock()
        (expiry,), = frappe.db.sql("SELECT expires FROM t026_invites WHERE state='sent' FOR UPDATE")
        assert expiry == state["start"] + 86400
        frappe.db.sql("UPDATE t026_clock SET frozen=%s", (expiry - int(action == "last-second"),))
        f.db.commit()
    elif state["contact_window"] and action in (
        "window-open", "window-last", "window-expired", "visit-last", "visit-start"
    ):
        # Change only this fixture's business clock. The first grants have their
        # full 24 hours. The replacement visit grant has just one hour left.
        f.db.lock()
        start = f.scalar("SELECT starts FROM slots WHERE id='s'")
        seconds_before = {"window-open": 90000, "window-last": 3601, "window-expired": 3600,
                          "visit-last": 1, "visit-start": 0}
        tick = start - seconds_before[action]
        assert tick > app.portal_time()
        if action == "window-open":
            frappe.db.sql("INSERT INTO t026_clock VALUES (%s)", (tick,))
        else:
            frappe.db.sql("UPDATE t026_clock SET frozen=%s", (tick,))
        assert app.portal_time() == tick
        f.db.commit()
    elif action == "no-email":
        state["email_hold"] = f.instruction("no_email")
    elif action == "allow-email":
        f.instruction("no_email", state.pop("email_hold"))
    elif action == "hold":
        state["hold"] = f.instruction("no_text_messages")
    elif action == "lift":
        f.instruction("no_text_messages", state.pop("hold"))
    elif action in ("disable", "enable"):
        f.db.lock()
        f.db.execute("UPDATE practices SET enabled=?", (int(action == "enable"),))
        f.db.commit()
    elif action in ("withdraw-invite", "restore-invite", "withdraw-assist", "restore-assist"):
        f.db.lock()
        operation, capability = action.split("-")
        args = (f.STAFF, f.A, f.OFF, capability)
        if operation == "withdraw":
            result = f.db.execute("DELETE FROM grants WHERE actor=? AND practice=? AND office=? AND capability=?", args)
            assert result.rowcount == 1
        else:
            f.db.execute("INSERT INTO grants VALUES(?,?,?,?)", args)
        f.db.commit()
    elif action in ("withdraw", "restore"):
        f.grant(action == "restore")
    elif action in ("unschedule", "reschedule", "undesignate", "designate"):
        f.db.lock()
        if action in ("unschedule", "reschedule"):
            frappe.db.set_value("Registry Staff Grant", "t026-schedule", "active", int(action == "reschedule"))
        else:
            frappe.db.set_value("Registry Roster Binding", f.bench.RENDERER, "is_clinician",
                                int(action == "designate"))
        f.db.commit()
    elif action in ("offline", "online"):
        f.db.lock()
        frappe.db.sql("UPDATE t026_feed SET available=%s", (int(action == "online"),))
        assert f.count("money") == (2 if action == "online" else 0)
        assert frappe.db.sql("SELECT COUNT(*) FROM t026_owner_money")[0][0] == 2
        f.db.commit()
    elif action == "repeat-published-values" and state["account_free"]:
        # Repeat the owner's current publication under the same practice lock.
        f.db.lock()
        assert f.count("visits") == 1 and f.count("money") == 2
        f.db.execute("UPDATE slots SET instructions=instructions, starts=starts, revision=revision WHERE id='s'")
        f.db.execute("UPDATE visits SET slot=slot, patient=patient, version=version, eligible=eligible")
        f.db.execute("UPDATE money SET eligible=eligible, version=version, guest=guest WHERE id='n'")
        f.db.commit()
    elif action == "instructions" and state["account_free"]:
        f.db.lock()
        assert f.db.execute("UPDATE slots SET revision=2, instructions='Use main entrance' "
                            "WHERE id='s' AND revision=1").rowcount == 1
        f.db.commit()
    elif action == "correct":
        revise_bill()
    elif action == "settle":
        result = f.settle()
        assert result == state.setdefault("receipt", result)
    elif action != "status":
        raise ValueError("Unknown control")
    return snapshot(state)


def serve():
    f.db = f.connect(portal_host=True)
    state = {"account_free": sys.argv[1:] in (["--account-free"], ["--contact-window"]),
             "household": sys.argv[1:] == ["--household"],
             "claim": sys.argv[1:] == ["--claim-rehearsal"],
             "contact_window": sys.argv[1:] == ["--contact-window"]}
    try:
        t026_store.check_browser_storage(installed=False)
        if frappe.conf.get("t026_invitation_inbox") == "mailpit":
            import t026_mail

            assert not t026_mail.messages()
            state.update(mail=t026_mail, reads=0, text_reads=0)
        state["opened"] = datetime.now(timezone.utc)
        initial_anchor = seed(state["account_free"], claim=state["claim"], household=state["household"])
        t026_store.check_browser_storage(installed=True)
        state["started"] = min(app.portal_time(), frappe.db.sql("SELECT UNIX_TIMESTAMP()")[0][0])
        if sys.argv[1:] == ["--idle"]:
            from frappe.sessions import get_expiry_period

            original = get_expiry_period()
            assert original.endswith(":00")
            state["idle"] = original[:-3]
            set_idle_window("00:01")
        print("READY", flush=True)
        for line in sys.stdin:
            # Queue two independent HTTP writers behind a single practice lock.
            action = line.strip()
            if action == "lock":
                frappe.db.rollback()
                f.db.lock()
                print("true", flush=True)
                continue
            if action in ("first", "release"):
                f.bench._wait_for_practice_locks(frappe, f.A, expected=1 if action == "first" else 2)
                if action == "release":
                    frappe.db.rollback()
                print("true", flush=True)
                continue
            frappe.db.rollback()
            result = control(action, state)
            if isinstance(result, dict):
                result["initial_anchor"] = initial_anchor
                assert result["anchor"] >= initial_anchor
            frappe.db.rollback()
            print(json.dumps(result), flush=True)
        if "mail" in state:
            assert state["reads"] == 2 * len(state["mail"].messages())
            payments = frappe.db.sql("SELECT COUNT(*) FROM t026_inbox WHERE channel='payment'")[0][0]
            assert state["text_reads"] == 2 * payments
        t026_store.check_browser_storage(installed=True)
    finally:
        frappe.db.rollback()
        try:
            if state.get("idle"):
                set_idle_window(state["idle"])
                print("IDLE RESTORED " + state["idle"], flush=True)
        finally:
            frappe.destroy()


if __name__ == "__main__":
    serve()
