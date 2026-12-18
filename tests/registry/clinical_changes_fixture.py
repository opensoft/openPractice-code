"""Single synthetic installation. All writers take the link journal's immediate transaction."""

from dataclasses import replace
from hashlib import sha256
import json
from uuid import uuid4

from open_practice import billing
from open_practice.claim_follow_up import Submission
from open_practice.charting import read_billing_facts
from open_practice.ehr_admission import retirement_proof
from open_practice.ehr_contract import EhrRefusal
from open_practice.ehr_wire import Refused, encode
from open_practice.frozen_837p import freeze_837p, render_frozen_837p
from open_practice.novitas_ack import correlate_acknowledgment
from open_practice.registry.context import RegistryAccessDenied
from open_practice.registry.patients import parse_identity
from open_practice.registry.tokens import canonical_json
from open_practice.registry.transport import ApiFault
from open_practice.tests.test_billing import FLU_SETTINGS
from open_practice.tests.test_novitas_ack import response_999, response_277
from ehr_link_fixture import LinkJournal


class ClinicalJournal(LinkJournal):
    def __init__(self, path, tokens, channels, *, retention=None):
        self.retention = retention
        super().__init__(path)
        self.tokens = tokens
        self.channels = channels
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS staff(practice,office,owner,operator,PRIMARY KEY(practice,office,owner));
            CREATE TABLE IF NOT EXISTS clinical_events(
                practice,issuer,message,digest,scope,outcome UNIQUE,reason,issued,received,
                PRIMARY KEY(practice,issuer,message));
            CREATE TABLE IF NOT EXISTS mismatches(
                practice,issuer,message,link,PRIMARY KEY(practice,issuer,message,link));
            CREATE TABLE IF NOT EXISTS counts(practice,period,total,PRIMARY KEY(practice,period));
            CREATE TABLE IF NOT EXISTS facts(scope,kind,ref,version,digest,guard,
                PRIMARY KEY(scope,kind,ref,version));
            CREATE TABLE IF NOT EXISTS charges(id PRIMARY KEY,scope,digest,owner,submission);
            CREATE TABLE IF NOT EXISTS provenance(
                id,line,scope,kind,ref,version,PRIMARY KEY(id,line,scope,kind,ref,version));
            CREATE INDEX IF NOT EXISTS fact_lines ON provenance(scope,kind,ref,version);
            CREATE TABLE IF NOT EXISTS traces(scope,charge,line,actor,at);
            CREATE TABLE IF NOT EXISTS effects(scope,charge,event,PRIMARY KEY(scope,charge,event));
            CREATE TABLE IF NOT EXISTS work(
                id PRIMARY KEY,scope,charge,event,owner,kind,decision,decided,UNIQUE(scope,charge));
            CREATE TABLE IF NOT EXISTS uploads(
                scope,charge,batch,outbound,evidence,PRIMARY KEY(scope,charge));
            CREATE TABLE IF NOT EXISTS claim_follow_up(
                id PRIMARY KEY,work_id UNIQUE,event,link_id,scope,charge,owner,action,requested_at,
                batch,outbound,evidence,UNIQUE(scope,charge));
            CREATE INDEX IF NOT EXISTS staff_claims ON claim_follow_up(batch,owner,charge);
            CREATE TABLE IF NOT EXISTS frozen(id PRIMARY KEY,snapshot UNIQUE,redacted,digest);
            CREATE TABLE IF NOT EXISTS restricted(id PRIMARY KEY,body BLOB);
            CREATE TABLE IF NOT EXISTS evidence(submission PRIMARY KEY,upload,sha999,sha277);
        """)

        self.install_retirement_table()

    def install_retirement_table(self):
        self.db.execute("CREATE TABLE IF NOT EXISTS retired_replies(event PRIMARY KEY,operator,proof)")

    def delivery(self, channel):
        return self.channels.get(channel)

    def member(self, route, actor):
        return self.db.execute("SELECT 1 FROM staff WHERE practice=? AND office=? AND owner=?",
                               (route.practice_id, route.office_id, actor)).fetchone() is not None

    def operator(self, practice):
        owners = self.db.execute(
            "SELECT DISTINCT owner FROM staff WHERE practice=? AND operator=1 LIMIT 2", (practice,),
        ).fetchall()
        return owners[0][0] if len(owners) == 1 else None

    def acceptance(self, key):
        return self.db.execute(
            """SELECT digest,outcome,r.event IS NOT NULL AS retired FROM clinical_events c
               LEFT JOIN retired_replies r ON r.event=c.outcome
               WHERE practice=? AND issuer=? AND message=?""", key,
        ).fetchone()

    def retire_withdrawal(self, route, mid, signatures, operator):
        cfg = self.retention
        if not cfg or (cfg["tenant"], cfg["practice"], cfg["chart"]) != (
            route.practice_id, route.practice_issuer, route.ehr_issuer
        ):
            raise EhrRefusal()
        row = self.db.execute(
            """SELECT digest,outcome,received FROM clinical_events
               WHERE practice=? AND issuer=? AND message=? AND reason IN ('withdrawn','entered_in_error')""",
            (route.practice_id, route.ehr_issuer, mid),
        ).fetchone()
        if not row:
            raise EhrRefusal()
        try:
            proof = retirement_proof(cfg, "registry", mid, row["digest"], row["received"], signatures)
        except Refused:
            raise EhrRefusal() from None
        self.db.execute("INSERT INTO retired_replies VALUES (?,?,?) ON CONFLICT(event) DO NOTHING",
                        (row["outcome"], operator, encode(proof)))

    def accept(self, key, digest, scope, event, reason, issued, received):
        self.db.execute("INSERT INTO clinical_events VALUES (?,?,?,?,?,?,?,?,?)",
                        (*key, digest, scope, event, reason, issued, received))

    def exception(self, key, link):
        self.db.execute("INSERT OR IGNORE INTO mismatches VALUES (?,?,?,?)", (*key, link))

    def count_exception(self, practice, period):
        self.db.execute("""INSERT INTO counts VALUES (?,?,1)
                        ON CONFLICT(practice,period) DO UPDATE SET total=total+1""", (practice, period))

    def counts(self, practice):
        return [dict(r) for r in self.db.execute(
            "SELECT period,total FROM counts WHERE practice=? ORDER BY period", (practice,),
        )]

    def known(self, scope, ref):
        return self.db.execute(
            "SELECT digest,guard FROM facts WHERE scope=? AND kind=? AND ref=? AND version=?", (scope, *ref),
        ).fetchone()

    def observe(self, scope, ref, digest):
        found = self.known(scope, ref)
        if not found:
            self.db.execute("INSERT INTO facts VALUES (?,?,?,?,?,NULL)", (scope, *ref, digest))
        elif found["digest"] != digest:
            raise EhrRefusal("version_content_conflict")

    def guard(self, scope, ref, event):
        self.db.execute("""UPDATE facts SET guard=? WHERE scope=? AND kind=? AND ref=? AND version=?
            AND guard IS NULL""", (event, scope, *ref))

    def guarded(self, scope, ref):
        return self.known(scope, ref)["guard"] is not None

    def affected(self, scope, ref):
        return [r[0] for r in self.db.execute(
            "SELECT DISTINCT id FROM provenance WHERE scope=? AND kind=? AND ref=? AND version=?", (scope, *ref),
        )]

    def support(self, scope, key, line):
        return [dict(r) for r in self.db.execute("""
            SELECT kind AS resource_type, ref AS id, version FROM provenance
            WHERE scope=? AND id=? AND line=? ORDER BY kind""", (scope, key, line))]

    def matches_support(self, scope, case, uses):
        expected = {(line, *ref) for line, refs in uses.items() for ref in refs}
        actual = self.db.execute("SELECT line,kind,ref,version FROM provenance WHERE scope=? AND id=?",
                                 (scope, case))
        return expected == {tuple(row) for row in actual}

    def trace_access(self, scope, case, line, actor, at):
        self.db.execute("INSERT INTO traces VALUES (?,?,?,?,?)", (scope, case, line, actor, at))

    def prepare(self, patient, case, msg, now):
        body = dict(msg["payload"])
        procedures = {p["id"]: p for p in body.pop("procedures", [])}
        facts = read_billing_facts(case["chart_encounter_ref"], {**msg, "payload": body})
        if (patient["patient_id"] != facts.subscriber_ref or case["subscriber_ref"] != patient["patient_id"]
                or case["coverage_verified"] is not True or case.get("charge_source", "Chart") != "Chart"):
            raise EhrRefusal()
        ids = [line["procedure_ref"] for line in case["charges"]]
        selected = []
        for key in ids:
            p = procedures.get(key)
            if not p or p["code"]["system"] != "urn:openpractice:test:hcpcs":
                raise EhrRefusal()
            selected.append((p["code"]["code"], p["quantity"]))
        facts = replace(facts, procedures=tuple(selected))
        identity = parse_identity(patient["legal_name"], patient["birth_date"])
        registry = {
            "legal_name_key": identity["match_key"], "birth_date": identity["birth_date"],
            "administrative_sex": patient["administrative_sex"],
        }
        return billing._claim_from_facts(case, facts, today=now.date(), roster=None, registry_identity=registry), ids

    def stage(self, scope, key, digest, lines, owner):
        self.db.execute("INSERT INTO charges VALUES (?,?,?,?,NULL)", (key, scope, digest, owner))
        self.db.executemany("INSERT INTO provenance VALUES (?,?,?,?,?,?)",
                            [(key, line, scope, *ref) for line, refs in lines.items() for ref in refs])

    def restage(self, scope, key, digest, lines, owner):
        old = self.db.execute("SELECT scope FROM charges WHERE id=?", (key,)).fetchone()
        if old:
            if old["scope"] != scope:
                raise RegistryAccessDenied()
            self.db.execute("DELETE FROM provenance WHERE id=?", (key,))
            self.db.execute("DELETE FROM charges WHERE id=?", (key,))
        self.stage(scope, key, digest, lines, owner)

    def mark_submitted(self, scope, key, digest, submission):
        changed = self.db.execute("""UPDATE charges SET submission=?
            WHERE id=? AND scope=? AND digest=? AND submission IS NULL
            AND NOT EXISTS(SELECT 1 FROM work WHERE charge=? AND scope=?)""",
            (submission, key, scope, digest, key, scope))
        if changed.rowcount != 1:
            raise ApiFault(409, "action_held")

    def submit(self, scope, key, digest, claim, now):
        submission = str(uuid4())
        self.mark_submitted(scope, key, digest, submission)
        control = self.db.execute("SELECT count(*) FROM frozen").fetchone()[0] + 1
        billing._validate_control(control)
        envelope = billing._test_envelope(FLU_SETTINGS, [claim], control)
        redacted, phi = freeze_837p(envelope, control_number=control, now=now)
        snapshot = str(uuid4())
        secret = self.tokens.cipher.encrypt(canonical_json([submission, snapshot, phi]))
        self.db.execute("INSERT INTO restricted VALUES (?,?)", (snapshot, secret))
        self.db.execute("INSERT INTO frozen VALUES (?,?,?,NULL)", (submission, snapshot, json.dumps(redacted)))
        payload = self.reconstruct(submission)
        billing.validate_test_batch(payload)
        sha = sha256(payload).hexdigest()
        self.db.execute("UPDATE frozen SET digest=? WHERE id=?", (sha, submission))
        self.record_upload(scope, key, Submission.recorded(submission, sha, snapshot, "synthetic-" + sha))
        reports = [response_999(payload, transaction=True), response_277(payload, summary_counts=True)]
        for report in reports:
            if correlate_acknowledgment(payload, report).status != "Accepted":
                raise ValueError("Synthetic response mismatch.")
        self.db.execute("INSERT INTO evidence VALUES (?,?,?,?)", (
            submission, "synthetic-" + sha, *[sha256(r).hexdigest() for r in reports],
        ))

    def reconstruct(self, submission):
        row = self.db.execute("SELECT * FROM frozen WHERE id=?", (submission,)).fetchone()
        sealed, = self.db.execute("SELECT body FROM restricted WHERE id=?", (row["snapshot"],)).fetchone()
        ref, snap, phi = json.loads(self.tokens.cipher.decrypt(sealed))
        payload = render_frozen_837p(json.loads(row["redacted"]), phi)
        if (ref != submission or snap != row["snapshot"]
                or row["digest"] and row["digest"] != sha256(payload).hexdigest()):
            raise ValueError("Frozen pair mismatch.")
        return payload

    def cover(self, route):
        if not self.member(route, "cover-1"):
            raise RegistryAccessDenied()
        return "cover-1"

    def charge(self, scope, case):
        return self.db.execute(
            "SELECT owner,submission,digest FROM charges WHERE id=? AND scope=?", (case, scope),
        ).fetchone()

    def record_effect(self, scope, case, event):
        self.db.execute("INSERT INTO effects VALUES (?,?,?)", (scope, case, event))

    def current_work(self, scope, case):
        return self.db.execute("SELECT * FROM work WHERE scope=? AND charge=?", (scope, case)).fetchone()

    def raise_work(self, scope, case, event, owner, kind):
        self.db.execute("""INSERT INTO work VALUES (?,?,?,?,?,?,NULL,NULL)
            ON CONFLICT(scope,charge) DO UPDATE SET id=excluded.id,event=excluded.event,
                owner=excluded.owner,kind=excluded.kind WHERE work.decision IS NULL""",
            (str(uuid4()), scope, case, event, owner, kind))

    def tasks(self, scope, owner):
        return [dict(r) for r in self.db.execute("""
            SELECT w.id, w.charge, w.kind, w.owner, w.decision, w.decided, w.event, e.issuer, e.received, e.reason
            FROM work w JOIN clinical_events e ON e.outcome=w.event AND e.scope=w.scope
            WHERE w.scope=? AND w.owner=? ORDER BY w.charge,w.rowid""", (scope, owner))]

    def task(self, scope, key, owner):
        return next((item for item in self.tasks(scope, owner) if item["id"] == key), None)

    def choose(self, scope, key, owner, action, at):
        changed = self.db.execute("""UPDATE work SET decision=?,decided=?
            WHERE id=? AND scope=? AND owner=? AND decision IS NULL
              AND (kind='review' OR (kind='correction' AND ?='correct'))""",
            (action, at, key, scope, owner, action))
        if changed.rowcount != 1:
            raise RegistryAccessDenied()

    def record_upload(self, scope, case, receipt):
        self.db.execute("INSERT INTO uploads VALUES (?,?,?,?,?)",
                        (scope, case, receipt.batch, receipt.outbound, receipt.evidence))

    def upload(self, scope, case):
        saved = self.db.execute("SELECT batch,outbound,evidence FROM uploads WHERE scope=? AND charge=?",
                                (scope, case)).fetchone()
        return Submission(*saved) if saved else None

    def add_follow_up(self, fields):
        self.db.execute("""INSERT INTO claim_follow_up
            VALUES (:id,:work_id,:event,:link_id,:scope,:charge,:owner,:action,:requested_at,
                    :batch,:outbound,:evidence)""", fields)

    def follow_up(self, scope, case):
        return self.db.execute("SELECT * FROM claim_follow_up WHERE scope=? AND charge=?", (scope, case)).fetchone()

    def assigned_requests(self, batch, owner):
        requests = self.db.execute("SELECT * FROM claim_follow_up WHERE batch=? AND owner=? ORDER BY charge",
                                   (batch, owner)).fetchall()
        expected = self.db.execute("""SELECT w.id FROM work w JOIN charges c
            ON w.scope=c.scope AND w.charge=c.id
            WHERE c.submission=? AND w.owner=? AND w.decision IS NOT NULL""", (batch, owner))
        if {r["work_id"] for r in requests} != {r["id"] for r in expected}:
            raise RegistryAccessDenied()
        return requests

    def simulated_receipt(self, batch):
        row = self.db.execute("""SELECT f.snapshot, f.digest, e.upload FROM frozen f
            JOIN evidence e ON e.submission=f.id WHERE f.id=?""", (batch,)).fetchone()
        if not row or sha256(self.reconstruct(batch)).hexdigest() != row["digest"]:
            raise RegistryAccessDenied()
        return Submission.recorded(batch, row["digest"], row["snapshot"], row["upload"])
