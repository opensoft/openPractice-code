"""Disposable QA only. Run after installing both apps on the empty localhost test sites.
All signers, actors and approvals below are synthetic. No shared QA credentials are used.
"""

import base64
import json
import os
import secrets
import sys
import time
from contextlib import contextmanager
from copy import deepcopy
from pathlib import Path
from uuid import uuid4

import frappe
import requests
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
from frappe.core.doctype.user.user import generate_keys
from open_chart import ehr_admission as chart_control
from open_chart import ehr_links as clinks
from open_chart import ehr_site as source

from open_practice import ehr_admission as practice_control
from open_practice import ehr_links as plinks
from open_practice import ehr_site as receiver
from open_practice.ehr_history import fingerprint
from open_practice.ehr_wire import CONTRACT, PINS, encode

SITES = Path("/home/frappe/frappe-bench/sites")
RUN = Path("/qa")
HOST = {"chart": "chart-qa.localhost", "practice": "practice-qa.localhost"}
CONTROL = {"chart": chart_control, "practice": practice_control}
ORIGIN = "http://127.0.0.1:18245"
EVENT = "SYN-VISIT-01"
OTHER = "SYN-VISIT-02"
SPARE2 = "a8af2511-fb73-41df-84ce-71fd99a941fc"
SPARE = "b8402c38-e903-4091-a58c-349009bd6acc"
LINK = "f16ae50b-2840-4cf2-83ba-e150e2a10701"
CURRENT = RUN / "witness.json"
ACTOR = {"chart": "ehr-clinician@example.com", "practice": "ehr-biller@example.com"}
INTEGRATION = "ehr-integration@example.com"


def guard(ok):
    if not ok:
        raise RuntimeError("Refusing non-disposable or non-empty EHR qualification")


def opt_in():
    guard(__debug__ and os.environ.get("QA_EHR_DISPOSABLE") == "1")


@contextmanager
def site(role):
    opt_in()
    guard(Path.cwd() == SITES and SITES.resolve() == SITES and not (SITES / HOST[role]).is_symlink())
    host = HOST[role]
    frappe.init(host, sites_path=str(SITES))
    try:
        guard(
            frappe.conf.db_host == "127.0.0.1"
            and all(
                str(frappe.conf.get(key)).startswith("redis://127.0.0.1:")
                for key in ("redis_queue", "redis_cache", "redis_socketio")
            )
        )
        frappe.connect()
        guard(frappe.local.site == host and "open_" + role in frappe.get_installed_apps())
        yield
        frappe.db.commit()
    except BaseException:
        if frappe.db:
            frappe.db.rollback()
        raise
    finally:
        frappe.destroy()


def provision_user(email, role=None):
    if not frappe.db.exists("User", email):
        doc = frappe.get_doc(
            {
                "doctype": "User",
                "email": email,
                "first_name": "Synthetic",
                "last_name": "Operator",
                "enabled": 1,
                "send_welcome_email": 0,
                "user_type": "System User",
            }
        )
        doc.insert()
    doc = frappe.get_doc("User", email)
    role = role or "Synthetic Exchange"
    if not frappe.db.exists("Role", role):
        frappe.get_doc({"doctype": "Role", "role_name": role, "desk_access": 1}).insert()
    doc.add_roles(role)
    pair = generate_keys(email)
    return pair["api_key"] + ":" + pair["api_secret"]


def b64(value):
    return base64.b64encode(value).decode()


def approvals(record, keys):
    return {
        "record": record,
        **{name: b64(key.sign(b"ehr-admission-v1\0" + encode(record))) for name, key in keys.items()},
    }


def publish(proof):
    tmp = CURRENT.with_suffix(".next")
    tmp.write_bytes(encode(proof))
    tmp.replace(CURRENT)


def bootstrap():
    guard(RUN.is_dir() and not RUN.is_symlink() and not CURRENT.exists())
    databases = set()
    for role in HOST:
        with site(role):
            guard("ehr_exchange" not in frappe.conf and frappe.conf.db_name not in databases)
            databases.add(frappe.conf.db_name)
            for (table,) in frappe.db.sql(
                "SELECT table_name FROM information_schema.tables WHERE table_schema=DATABASE()"
            ):
                if table.startswith("ehr_"):
                    guard(
                        table.replace("_", "").isalnum()
                        and not frappe.db.sql(f"SELECT 1 FROM `{table}` LIMIT 1")
                    )
    # Neither site is bound yet. Ordinary migrations intentionally skip this schema.
    from open_chart import ehr_store as chart_store

    from open_practice import ehr_store as practice_store

    for role, store in (("chart", chart_store), ("practice", practice_store)):
        with site(role):
            store.create_tables()


def provision(*, synthetic_workspace=False):
    tokens, operators = {}, {}
    keys = {name: Ed25519PrivateKey.generate() for name in HOST}
    for role in HOST:
        with site(role):
            guard(not frappe.db.sql("SELECT 1 FROM ehr_control"))
            tokens[role] = provision_user(INTEGRATION)
            operators[role] = provision_user(ACTOR[role], "Synthetic " + role)
            if role == "practice":
                frappe.get_doc("User", ACTOR[role]).add_roles("OpenPractice Test Biller")
    cfg = dict(
        chart="SYN-CHART",
        practice="SYN-PRACTICE",
        tenant="SYN-TEST",
        current_record=str(CURRENT),
        transport_key=secrets.token_hex(32),
        approvers={
            name: b64(key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw))
            for name, key in keys.items()
        },
        link_key=secrets.token_hex(32),
        patient_link_pin=clinks.PIN,
        links={
            LINK: dict(
                encounters=[EVENT, OTHER, "SYN-THIRD"],
                patient="SYN-EHR",
                subscriber="BILLING-TEST-000001",
                billing_access="active",
                historical_withdrawals=True,
            ),
            SPARE2: dict(
                encounters=[], patient="SYN-FIFTH", subscriber="BILLING-TEST-000005", billing_access="active"
            ),
            SPARE: dict(
                encounters=[],
                patient="SYN-OTHER",
                subscriber="BILLING-TEST-000002",
                billing_access="active",
            ),
        },
    )
    if synthetic_workspace:
        cfg.update(workspace_mode="synthetic-qa", links={})
    for role, host in HOST.items():
        path = SITES / host / "site_config.json"
        doc = json.loads(path.read_text())
        if role == "practice":
            doc["open_practice_novitas_test"] = 1
            if synthetic_workspace:
                doc["open_practice_practicelab"] = 1
        doc["ehr_exchange"] = dict(
            cfg,
            role=role,
            local_site=host,
            peer_site=HOST["chart" if role == "practice" else "practice"],
            integration_user=INTEGRATION,
            origin=ORIGIN,
            peer_token=tokens["chart" if role == "practice" else "practice"],
            link_operators=[ACTOR[role]],
            operators={ACTOR[role]: "SYN-OPERATOR"},
            operator_role="Synthetic " + role,
        )
        path.write_text(json.dumps(doc))
    record = dict(
        pair=chart_control.pair_id(cfg),
        contract=CONTRACT,
        pins=PINS,
        legacy_reconciled=True,
        sequence=1,
        previous=None,
        phase="legacy",
        entries={},
        closed={},
    )
    proof = approvals(record, keys)
    publish(proof)
    for role in HOST:
        with site(role):
            CONTROL[role].install(proof)
    return keys, operators, tokens


def request(role, method, token, *, deny=False, **payload):
    with requests.Session() as session:
        session.trust_env = False
        module = "ehr_links" if method == "revoke" else "ehr_site"
        resp = session.post(
            ORIGIN + "/api/method/open_" + role + "." + module + "." + method,
            headers={"Host": HOST[role], "Authorization": "token " + token},
            json=payload,
            timeout=30,
            allow_redirects=False,
        )
    if deny:
        kind = (
            resp.json().get("exc_type")
            if resp.headers.get("Content-Type", "").startswith("application/json")
            else None
        )
        assert resp.status_code >= 400 and kind == "Refused", (
            "unexpected refusal",
            role,
            method,
            resp.status_code,
            kind,
        )
        return
    if resp.status_code != 200:
        raise AssertionError(
            (
                role,
                method,
                resp.status_code,
                resp.json().get("exc_type")
                if resp.headers.get("Content-Type", "").startswith("application/json")
                else "no-json",
            )
        )
    return resp.json()["message"]


def snapshot(version=1):
    item = {
        "id": "SYN-DX",
        "version": version,
        "category": "encounter-diagnosis",
        "rank": 1,
        "encounter_ref": EVENT,
        "code": {"system": "http://hl7.org/fhir/sid/icd-10-cm", "code": "Z23" if version > 1 else "I10"},
    }
    if version > 1:
        item["supersedes"] = {"resource_type": "Condition", "id": "SYN-DX", "version": version - 1}
    return {
        "result": "facts",
        "confirm_all_diagnoses": True,
        "encounter": {
            "id": EVENT,
            "version": version,
            "status": "finished",
            "period": {"start": "2026-12-12T10:00:00Z"},
        },
        "conditions": [item],
    }


def next_record(phase, keys, **changes):
    old = json.loads(CURRENT.read_bytes())["record"]
    return approvals(
        dict(old, phase=phase, previous=fingerprint(old), sequence=old["sequence"] + 1, **changes), keys
    )


def stage(proof, roles=("practice", "chart")):
    for role in roles:
        with site(role):
            CONTROL[role].install(proof)


def refuse(fn):
    try:
        fn()
    except (chart_control.Refused, practice_control.Refused):
        return
    raise AssertionError("expected refusal")


def dispatch():
    with site("chart"):
        return source.dispatch()


def inventory():
    with site("chart"):
        return {
            mid: dict(scope=scope, digest=digest, until=int(time.time()) + 600)
            for mid, (scope, digest) in chart_control.pending(
                chart_control.pair_id(frappe.conf.ehr_exchange)
            ).items()
        }


def counts(role, table):
    with site(role):
        return frappe.db.sql(f"SELECT count(*) FROM ehr_{table}")[0][0]


def installation_limit(keys, original):
    # Populate only queue metadata, not a thousand live clinical requests.
    entries = deepcopy(original)
    additions = []
    sample = next(iter(entries.values()))
    for _ in range(chart_control.MAX_LEGACY - len(entries)):
        mid = str(uuid4())
        data = dict(sample, digest=fingerprint(mid))
        entries[mid] = data
        additions.append((mid, data))
    record = next_record("frozen", keys, entries=entries)
    excess = next_record("frozen", keys, entries={**entries, str(uuid4()): sample})
    for role in HOST:
        with site(role):
            frappe.db.savepoint("capacity")
            control = CONTROL[role]
            cfg = frappe.conf.ehr_exchange
            if role == "chart":
                for mid, data in additions:
                    frappe.db.sql(
                        """INSERT INTO ehr_outbox(pair,scope,message_id,source_event,
                         wire_version,binding,status,next_due) VALUES(%s,%s,%s,%s,'1.0',%s,'ready',0)""",
                        (control.pair_id(cfg), data["scope"], mid, mid, data["digest"]),
                    )
            refuse(lambda control=control: control.install(excess))
            control.install(record)
            refuse(lambda control=control, cfg=cfg: control.locked(cfg))
            frappe.db.rollback(save_point="capacity")
            assert control.locked(cfg).phase == "legacy"
    print("1,000-entry installation rolled back on both sites, 1,001 refused")


def billing_review(visit, revision, target):
    """Exercise actual case/batch submission in a rollback-only transaction."""
    from open_practice.ehr_store import SiteLedger
    from open_practice.ehr_transport import channel

    from open_practice.clinical_facts import Receiver
    from open_practice.tests.test_billing import SETTINGS

    with site("practice"):
        frappe.db.savepoint("case_fixture")
        try:
            settings = frappe.get_single("OpenPractice EDI Settings")
            settings.update({**SETTINGS, "first_interchange_control": 500001})
            settings.save()
            frappe.set_user(ACTOR["practice"])
            case = frappe.get_doc(
                doctype="OpenPractice Billing Case",
                chart_encounter_ref=visit,
                coverage_verified=1,
                charges=[
                    {"procedure_code": "99213", "charge": "149.90", "units": 1, "diagnosis_pointers": "1"}
                ],
            ).insert()
            assert case.chart_revision == revision
            case.submit()
            batch = frappe.get_doc(
                doctype="OpenPractice Claim Batch", billing_cases=[{"billing_case": case.name}]
            ).insert()
            batch.submit()
            assert case.reload().claim_batch == batch.name and not batch.reload().billing_cases
            frozen = batch.frozen_billing, batch.file_sha256, batch.phi_snapshot_ref
            assert receiver.review_status(visit, revision) == "unchanged"
            peer = channel(frappe.conf.ehr_exchange, LINK, "2.0")
            ledger = SiteLedger()
            assert Receiver(peer, ledger)._withdraw(ledger, target)
            assert receiver.review_status(visit, revision) == "hold_for_review"
            # Local synthetic transmission evidence only. No outbound claim.
            batch.portal_reference = "SYN-SENT"
            batch.save()
            assert receiver.review_status(visit, revision) == "review_correction_or_void"
            batch.reload()
            assert frozen == (batch.frozen_billing, batch.file_sha256, batch.phi_snapshot_ref)
            refuse(lambda: receiver.review_status(OTHER, revision))
        finally:
            frappe.db.rollback(save_point="case_fixture")
    print(
        "real synthetic case and batch submit, pre/post portal evidence, unchanged frozen copy and rollback passed"
    )


def early_withdrawal(users, retire):
    # OTHER was delivered but its clinical data was never read.
    refs = [
        {"resource_type": "Encounter", "id": OTHER, "version": 1},
        {"resource_type": "Condition", "id": "SYN-DX-OTHER", "version": 1},
    ]
    request(
        "chart", "withdraw", users["chart"], deny=True, encounter=OTHER, event=str(uuid4()), targets=refs[:1]
    )
    mid = request("chart", "withdraw", users["chart"], encounter=OTHER, event=str(uuid4()), targets=refs)
    assert dispatch() == 1 and counts("practice", "unresolved_withdrawals") == 2
    refuse(lambda: stage(retire, ("practice",)))
    with site("practice"):
        frappe.set_user(ACTOR["practice"])
        refuse(lambda: receiver.resolve_unseen(LINK, str(uuid4()), refs[0], str(uuid4())))
        for ref in refs:
            receiver.resolve_unseen(LINK, mid, ref, str(uuid4()))
        refuse(lambda: receiver.resolve_unseen(LINK, mid, refs[1], str(uuid4())))
        assert (
            frappe.db.sql("SELECT COUNT(*) FROM ehr_withdrawal_review WHERE resolved IS NOT NULL")[0][0] == 2
        )
    request("practice", "review", users["practice"], deny=True, encounter=OTHER)
    print("whole encounter, early withdrawal, audited resolution and continued ineligibility passed")


def partial_withdrawal(users):
    visit = "SYN-THIRD"

    def sign_version(v):
        data = snapshot(v)
        data["encounter"]["id"] = data["conditions"][0]["encounter_ref"] = visit
        data["conditions"][0]["id"] = "SYN-THIRD-DX"
        if v == 1:
            data["conditions"][0]["rank"] = 2
            data["conditions"].insert(
                0,
                dict(
                    data["conditions"][0],
                    id="SYN-FIRST",
                    rank=1,
                    code={"system": "http://hl7.org/fhir/sid/icd-10-cm", "code": "E11.9"},
                ),
            )
            data["procedures"] = [
                {
                    "id": "SYN-P",
                    "version": 1,
                    "encounter_ref": visit,
                    "code": {"system": "urn:synthetic", "code": "TEST"},
                }
            ]
        else:
            data["conditions"][0]["supersedes"]["id"] = "SYN-THIRD-DX"
        request("chart", "sign", users["chart"], encounter=visit, event=str(uuid4()), snapshot=data)
        assert dispatch() == 1

    sign_version(1)
    target = {"resource_type": "Procedure", "id": "SYN-P", "version": 1}
    unmatched_reviews(target)
    rev = request("practice", "review", users["practice"], encounter=visit)["revision"]
    billing_review(visit, rev, target)
    event = str(uuid4())
    mid = request(
        "chart",
        "withdraw",
        users["chart"],
        encounter=visit,
        event=event,
        targets=[target],
        reason="entered_in_error",
    )
    request("chart", "withdraw", users["chart"], deny=True, encounter=visit, event=event, targets=[target])
    assert dispatch() == 1
    with site("practice"):
        from open_practice.ehr_store import SiteLedger
        from open_practice.ehr_transport import channel

        from open_practice.clinical_facts import Receiver

        outcome = frappe.db.sql("SELECT outcome FROM ehr_receipts WHERE event=%s", (mid,))[0][0]
        assert json.loads(outcome)["reason"] == "entered_in_error"
        peer = channel(frappe.conf.ehr_exchange, LINK, "2.0")
        assert Receiver(peer, SiteLedger()).affected_revisions(target) == [rev]
    assert request("practice", "review", users["practice"], encounter=visit)["diagnosis_count"] == 2
    request(
        "chart",
        "withdraw",
        users["chart"],
        encounter=visit,
        event=str(uuid4()),
        targets=[{"resource_type": "Condition", "id": "SYN-FIRST", "version": 1}],
        reason="entered_in_error",
    )
    assert dispatch() == 1
    request("practice", "review", users["practice"], deny=True, encounter=visit)
    sign_version(2)
    assert request("practice", "review", users["practice"], encounter=visit)["revision"] != rev
    print("procedure-only error, affected revisions, surviving diagnosis and next correction passed")


def link_batch(users):
    from unittest.mock import patch

    for uid in (SPARE, SPARE2):
        request("chart", "revoke", users["chart"], uid=uid, event=str(uuid4()), reason="peer_request")
    with site("chart"):
        original = clinks.exchange
        tried = []

        def fail_first(cfg, uid, *args, **kwargs):
            tried.append(uid)
            if len(tried) == 1:
                raise TimeoutError
            return original(cfg, uid, *args, **kwargs)

        with patch.object(clinks, "exchange", side_effect=fail_first):
            assert clinks.dispatch() == 1
        assert set(tried) == {SPARE, SPARE2}
        frappe.db.sql("UPDATE ehr_links SET due=0 WHERE state='queued'")
        assert clinks.dispatch() == 1
    with site("practice"):

        def effective_end():
            return frappe.db.sql("SELECT effective_end FROM ehr_revoked WHERE uid=%s", (SPARE,))[0][0]

        end = effective_end()
        with patch.object(plinks, "time") as clock:
            clock.time.return_value = end + 10
            plinks._revoke(frappe.conf.ehr_exchange, SPARE)
        assert end and effective_end() == end
    print("two independent revocations, isolated retry and first effective end passed")


def receipt_recovery(leased, gate, mid):
    from unittest.mock import patch

    cfg = frappe.conf.ehr_exchange
    job = (*leased[:-1], gate)
    deadline = gate.record["entries"][mid]["until"]
    original = source.exchange
    with patch.object(chart_control, "time") as clock:
        clock.time.return_value = deadline - 1

        def late(*args, **kwargs):
            result = original(*args, **kwargs)
            clock.time.return_value = deadline + 1
            return result

        with patch.object(source, "exchange", side_effect=late):
            assert source._send(cfg, job) == "accepted"
            assert clock.time.return_value > deadline
    print("late acknowledgement accepted without permitting an expired redelivery")


def dispositions(keys, mid, unseen):
    from unittest.mock import patch

    with site("practice"):
        accepted = frappe.db.sql("SELECT accepted FROM ehr_receipts WHERE event=%s", (mid,))[0][0]
    proof = next_record(
        "retired", keys, closed={mid: "accepted", unseen: "expired"}, recovered={mid: accepted}
    )
    changed = next_record(
        "retired",
        keys,
        closed={mid: "accepted", unseen: "expired"},
        recovered={mid: "2020-01-01T00:00:00+00:00"},
    )
    record = proof["record"]
    other = str(uuid4())
    for role, control in CONTROL.items():
        with site(role):
            frappe.db.savepoint("disposition")
            cfg = frappe.conf.ehr_exchange
            if role == "practice":
                issuer = fingerprint([cfg["tenant"], cfg["chart"]])
                for event, digest in (
                    (unseen, record["entries"][unseen]["digest"]),
                    (other, fingerprint(other)),
                ):
                    frappe.db.sql(
                        "INSERT INTO ehr_pending_deliveries VALUES(%s,%s,%s)", (issuer, event, digest)
                    )
                frappe.db.sql(
                    "INSERT INTO ehr_pending_edges VALUES(%s,%s,%s)",
                    (record["entries"][unseen]["scope"], fingerprint(unseen), fingerprint(other)),
                )
            refuse(lambda: control.install(proof))
            with patch.object(control, "time") as clock:
                clock.time.return_value = max(row["until"] for row in record["entries"].values()) + 1
                if role == "practice":
                    refuse(lambda: control.install(changed))
                control.install(proof)
                with patch.object(control, "witness", return_value=record):
                    assert control.locked(cfg).phase == "retired"
                if role == "practice":
                    assert frappe.db.sql("SELECT event FROM ehr_pending_deliveries")[0][0] == other
                    assert frappe.db.sql("SELECT event FROM ehr_expired_corrections")[0][0] == unseen
                    assert frappe.db.sql("SELECT 1 FROM ehr_pending_edges")
                else:
                    assert dict(frappe.db.sql("SELECT message_id,status FROM ehr_outbox"))[mid] == "accepted"
                    assert (
                        dict(frappe.db.sql("SELECT message_id,status FROM ehr_outbox"))[unseen] == "expired"
                    )
            frappe.db.rollback(save_point="disposition")
    print(
        "signed receipt reconciliation, pending expiry with preserved clinical edges and separate 2.0 work passed"
    )


def unmatched_reviews(target):
    # Identifiers alone must not block a future, independently signed read.
    from open_chart.ehr_transport import channel
    from open_chart.ehr_wire import RETRACT

    with site("chart"):
        peer = channel(frappe.conf.ehr_exchange, LINK, "2.0")
        pub = source.Publisher(peer, source.SiteLedger())
        messages = [
            pub._message(RETRACT, {"resource_refs": [target], "retraction_reason": "withdrawn"})
            for _ in range(2)
        ]
        packets = [b64(peer.pack("notify", m)) for m in messages]
    with site("practice"):
        frappe.db.savepoint("unmatched")
        try:
            for wire in [*packets, packets[0]]:
                frappe.set_user(INTEGRATION)
                receiver.receive(LINK, "2.0", wire)
            frappe.set_user(ACTOR["practice"])
            for i, m in enumerate(messages):
                receiver.resolve_unseen(LINK, m["message_id"], target, str(uuid4()))
                assert bool(frappe.db.sql("SELECT 1 FROM ehr_unresolved_withdrawals")) == (i == 0)
            assert receiver.review("SYN-THIRD")["diagnosis_count"] == 2
        finally:
            frappe.db.rollback(save_point="unmatched")
    print(
        "two distinct unseen withdrawals and duplicate delivery audited independently without a false guard"
    )


def qualify():
    keys, users, integrations = provision()
    print("site control installed at 1.0 with separate test identities", flush=True)
    event = str(uuid4())

    def sign(v, identity):
        return request("chart", "sign", users["chart"], encounter=EVENT, event=identity, snapshot=snapshot(v))

    def review():
        return request("practice", "review", users["practice"], encounter=EVENT)

    def status(rev):
        return request("practice", "review_status", users["practice"], encounter=EVENT, revision=rev)

    request(
        "chart", "sign", integrations["chart"], deny=True, encounter=EVENT, event=event, snapshot=snapshot()
    )
    assert not inventory()
    invalid = snapshot()
    invalid["conditions"][0]["code"] = {"wrong": "missing system and code"}
    request("chart", "sign", users["chart"], deny=True, encounter=EVENT, event=event, snapshot=invalid)
    assert not inventory() and counts("chart", "encounters") == 0 and counts("chart", "events") == 0
    print("invalid signed change rolled back with no snapshot, queue event or delivery")
    mid = sign(1, event)
    assert mid == sign(1, event)
    assert len(inventory()) == 1
    # Force failure after signing and verify the durable retry keeps its original identity.
    with site("chart"):
        from unittest.mock import patch

        with patch.object(source, "exchange", side_effect=TimeoutError):
            assert source.dispatch(limit=1) == 0
        row = frappe.db.sql(
            "SELECT attempts,status,next_due,source_event FROM ehr_outbox WHERE message_id=%s", (mid,)
        )[0]
        assert row[0:2] == (1, "ready") and row[2] > time.time() and row[3] == event
        frappe.db.sql("UPDATE ehr_outbox SET next_due=0 WHERE message_id=%s", (mid,))
    print("transport timeout retained the original event for a delayed retry")
    partial = next_record("frozen", keys, entries=inventory())
    stage(partial, ("practice",))
    # A second visit has never reached the receiver when we freeze.
    other = snapshot()
    other["encounter"]["id"] = other["conditions"][0]["encounter_ref"] = OTHER
    other["conditions"][0]["id"] = "SYN-DX-OTHER"
    unseen = request("chart", "sign", users["chart"], encounter=OTHER, event=str(uuid4()), snapshot=other)
    assert len(inventory()) == 2
    refuse(lambda: stage(partial, ("chart",)))
    request("practice", "review", users["practice"], deny=True, encounter=EVENT)
    with site("practice"):
        refuse(lambda: practice_control.abort_stage(next_record("frozen", keys, entries={})))
        practice_control.abort_stage(partial)
        refuse(lambda: practice_control.install(partial))
    assert counts("practice", "aborts") == 1
    print("inventory changed during staging, stale candidate aborted before publication")
    before = review()
    request(
        "practice",
        "review_status",
        users["practice"],
        deny=True,
        encounter=OTHER,
        revision=before["revision"],
    )
    assert before["diagnosis_count"] == 1 and status(before["revision"]) == "unchanged"
    with site("practice"):
        frappe.set_user(ACTOR["practice"])
        case = frappe.get_doc({"doctype": "OpenPractice Billing Case", "chart_encounter_ref": EVENT})
        case.validate()
        assert case.chart_revision == before["revision"] and case.diagnosis_count == 1
    print("1.0 sign, authorization, event deduplication and cross-site read passed", flush=True)
    with site("chart"):
        leased = source._lease(frappe.conf.ehr_exchange)
        assert source._send(frappe.conf.ehr_exchange, leased) == "accepted"
        # Drop the acknowledgement before the worker records its result.
        frappe.db.sql("UPDATE ehr_outbox SET next_due=0 WHERE message_id=%s", (mid,))
    assert counts("practice", "receipts") == 1
    legacy = json.loads(CURRENT.read_bytes())
    frozen = next_record("frozen", keys, entries=inventory())
    installation_limit(keys, frozen["record"]["entries"])
    with site("chart"):
        from frappe.utils.password import decrypt

        source_message = json.loads(decrypt(leased[3]))
    bad = deepcopy(frozen)
    bad["chart"] = bad["practice"]
    refuse(lambda: stage(bad))
    refuse(lambda: stage(next_record("frozen", keys, entries={}), ("chart",)))
    # A committed incompatible legacy reference must hold the freeze, even
    # on a historical link. Roll back this synthetic probe before proceeding.
    for role in HOST:
        with site(role):
            frappe.db.savepoint("historical")
            gate = CONTROL[role].locked(frappe.conf.ehr_exchange)
            incompatible = deepcopy(source_message)
            incompatible["payload"]["resource_refs"][0]["version"] = 2**53
            gate.observe(incompatible)
            refuse(lambda role=role: CONTROL[role].install(frozen))
            frappe.db.rollback(save_point="historical")
    stage(frozen, ("practice",))
    request("practice", "review", users["practice"], deny=True, encounter=EVENT)
    stage(frozen)
    publish(frozen)
    assert dispatch() == 0
    request("practice", "review", users["practice"], deny=True, encounter=EVENT)
    corrected = sign(2, str(uuid4()))
    with site("chart"):
        versions = dict(frappe.db.sql("SELECT message_id,wire_version FROM ehr_outbox"))
        assert versions == {mid: "1.0", unseen: "1.0", corrected: "2.0"}
    assert dispatch() == 0
    print("bilateral approval, invalid inventory, read freeze and unsent new work passed", flush=True)
    drain = next_record("drain", keys)
    stage(drain)
    publish(drain)
    stage(drain)
    dispositions(keys, mid, unseen)
    with site("chart"):
        gate = chart_control.locked(frappe.conf.ehr_exchange)
        from frappe.utils.password import decrypt
        from open_chart.ehr_transport import channel

        peer = channel(frappe.conf.ehr_exchange, LINK, "1.0")
        original = json.loads(decrypt(leased[3]))
        gate.admit(peer, original)
        receipt_recovery(leased, gate, mid)
        altered = deepcopy(original)
        altered["message_id"] = str(uuid4())
        refuse(lambda: gate.admit(peer, altered))
        altered = deepcopy(original)
        altered["payload"]["resource_refs"][0]["id"] = "SYN-OTHER"
        refuse(lambda: gate.admit(peer, altered))
        from unittest.mock import patch

        with patch.object(chart_control, "time") as clock:
            clock.time.return_value = gate.record["entries"][mid]["until"]
            refuse(lambda: gate.admit(peer, original))
        refuse(
            lambda: chart_control.transition(gate.record, next_record("drain", keys, entries={})["record"])
        )
        body = frappe.db.sql("SELECT envelope FROM ehr_outbox WHERE message_id=%s", (unseen,))[0][0]
        unseen_message = json.loads(decrypt(body))
        wire = b64(peer.pack("notify", unseen_message))
    # Let the initial check pass and expire after receiver.accept, before commit.
    # The HTTP transaction must roll back, so this remains an unseen delivery.
    with patch.object(practice_control, "time") as clock:
        clock.time.side_effect = [time.time(), frozen["record"]["entries"][unseen]["until"]]
        request(
            "practice", "receive", integrations["practice"], uid=LINK, version="1.0", wire=wire, deny=True
        )
        assert clock.time.call_count == 2
    assert counts("practice", "receipts") == 1
    print("expiry during acceptance rolled back before the receipt committed", flush=True)
    link_batch(users)
    assert counts("practice", "revoked") == 2
    with site("chart"):
        from open_chart.ehr_wire import RETRACT

        inactive = channel(frappe.conf.ehr_exchange, SPARE, "1.0")
        refuse(lambda: inactive.require(RETRACT))
    print(
        "unrecorded, changed, expired and altered cohort refused, patient-link 1.0 during drain passed",
        flush=True,
    )
    start = time.monotonic()
    # A fresh worker has no access to this process's lease, HTTP client or keys.
    import subprocess

    proc = subprocess.run(
        [sys.executable, "-B", str(Path(__file__).resolve()), "--worker"],
        capture_output=True,
        timeout=90,
    )
    assert proc.returncode == 0, "fresh worker failed"
    print("fresh worker started and delivered three in", round(time.monotonic() - start, 3), "seconds")
    assert not inventory() and counts("practice", "receipts") == 3
    with site("chart"):
        assert dict(frappe.db.sql("SELECT message_id,attempts FROM ehr_outbox")) == {
            mid: 3,
            unseen: 1,
            corrected: 1,
        }
        assert not frappe.db.sql("SELECT 1 FROM ehr_outbox WHERE status!='accepted' OR envelope IS NOT NULL")
    after = review()
    assert before["revision"] != after["revision"] and status(before["revision"]) == "hold_for_review"
    assert status(after["revision"]) == "unchanged"
    print("legacy lost-ack retry, 2.0 correction, reread and review hold passed", flush=True)
    request(
        "chart",
        "withdraw",
        users["chart"],
        encounter=EVENT,
        event=str(uuid4()),
        targets=[{"resource_type": "Condition", "id": "SYN-DX", "version": 1}],
    )
    assert dispatch() == 1
    assert review() == after and status(after["revision"]) == "unchanged"
    print("2.0 withdrawal of historical 1.0 version preserves corrected revision")
    retire = next_record("retired", keys, closed={mid: "accepted", unseen: "accepted"})
    early_withdrawal(users, retire)
    stage(retire)
    publish(retire)
    stage(retire)
    with site("chart"):
        refuse(lambda: source._send(frappe.conf.ehr_exchange, leased))
        refuse(lambda: chart_control.locked(frappe.conf.ehr_exchange).admit(peer, original))
    with site("practice"):
        frappe.db.savepoint("stale_site")
        frappe.db.sql(
            "UPDATE ehr_control SET revision=%s,record_json=%s WHERE pair=%s",
            (fingerprint(legacy["record"]), encode(legacy["record"]).decode(), legacy["record"]["pair"]),
        )
        refuse(lambda: practice_control.locked(frappe.conf.ehr_exchange))
        frappe.db.rollback(save_point="stale_site")
    partial_withdrawal(users)
    publish(legacy)
    request("practice", "review", users["practice"], deny=True, encounter=EVENT)
    publish(retire)
    request("practice", "revoke", users["practice"], uid=LINK, event=str(uuid4()), reason="peer_request")
    with site("practice"):
        assert plinks.dispatch() == 1
    assert counts("chart", "revoked") == 3
    request("practice", "review", users["practice"], deny=True, encounter=EVENT)
    print("patient-link 1.0 after retirement and ended-link read denial passed", flush=True)
    request(
        "chart",
        "withdraw",
        users["chart"],
        encounter=EVENT,
        event=str(uuid4()),
        targets=[{"resource_type": "Condition", "id": "SYN-DX", "version": 2}],
    )
    assert dispatch() == 1
    assert status(after["revision"]) == "hold_for_review"
    request("practice", "review", users["practice"], deny=True, encounter=EVENT)
    assert counts("practice", "receipts") == 10
    for table in (
        "pending",
        "pending_deliveries",
        "provisional",
        "pending_edges",
        "unresolved_withdrawals",
    ):
        assert counts("practice", table) == 0, table
    with site("practice"):
        assert frappe.db.count("OpenPractice Billing Case") == 0
    print("stale checkpoint refusal, retired admission, withdrawal and no financial writes passed")


def main(scenario=qualify, *, sites_only=False):
    import logging
    from threading import Thread

    from frappe.app import application
    from werkzeug.serving import make_server

    opt_in()
    os.chdir(SITES)
    if sys.argv[1:] == ["--worker"]:
        guard(CURRENT.is_file() and dispatch() == 3)
        return
    guard(len(sys.argv) == 1)
    if sites_only:
        from openchart_provision import bootstrap_hub

        bootstrap_hub()
    else:
        bootstrap()
    logging.getLogger("werkzeug").setLevel(logging.ERROR)
    if scenario is not qualify:
        from werkzeug.middleware.shared_data import SharedDataMiddleware

        application = SharedDataMiddleware(application, {"/assets": str(SITES / "assets")})
    server = make_server("127.0.0.1", 18245, application, threaded=True)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        scenario()
    finally:
        server.shutdown()
        thread.join()
        server.server_close()


if __name__ == "__main__":
    main()
