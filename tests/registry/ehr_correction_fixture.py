"""Synthetic patient correction requests, an isolated journal and a controllable UTC clock."""

from contextlib import contextmanager
from copy import deepcopy
import json
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

from open_practice.ehr_contract import EhrRefusal, load_validator
from open_practice.registry import patients
from open_practice.registry.ehr_corrections import CorrectionRoute, Corrections, REQUEST
from open_practice.registry.ehr_link import DIGEST
from open_practice.registry.ehr_review import CORRECTION
from open_practice.registry.transport import ApiFault
from ehr_publication_fixture import PublicationChart, PublicationJournal, PublicationTrial


class CorrectionJournal(PublicationJournal):
    def __init__(self, path):
        super().__init__(path)
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS corrections (
                work_id TEXT PRIMARY KEY, link_id TEXT NOT NULL, issuer TEXT NOT NULL, message_id TEXT NOT NULL,
                request_id TEXT NOT NULL, fingerprint TEXT NOT NULL, sealed BLOB NOT NULL, owner TEXT NOT NULL,
                cover TEXT NOT NULL, controller TEXT NOT NULL, received INTEGER NOT NULL, due INTEGER NOT NULL,
                tier INTEGER NOT NULL, state TEXT NOT NULL DEFAULT 'pending', reason TEXT, decider TEXT,
                decided INTEGER, resolution TEXT, signature TEXT, audit BLOB,
                UNIQUE(issuer,request_id), UNIQUE(issuer,message_id)
            );
            CREATE INDEX IF NOT EXISTS open_work ON corrections(link_id,state,due);
            CREATE TABLE IF NOT EXISTS escalations (
                work_id TEXT, recipient TEXT, raised INTEGER NOT NULL, PRIMARY KEY(work_id,recipient)
            );
        """)

    def transition(self, row, state, message, actor, reason):
        super().transition(row, state, message, actor, reason)
        if state in ("revoked", "superseded"):
            self.db.execute("""
                UPDATE corrections SET state='closed_unapplied',reason=? WHERE link_id=? AND state='pending'
            """, (state, row["link_id"]))

    def request_by_issuer(self, issuer, request_id):
        return self.db.execute("SELECT * FROM corrections WHERE issuer=? AND request_id=?",
                               (issuer, request_id)).fetchone()

    def correction(self, work_id):
        return self.db.execute("SELECT * FROM corrections WHERE work_id=?", (work_id,)).fetchone()

    def add_correction(self, item):
        self.db.execute("""
            INSERT INTO corrections(work_id,link_id,issuer,message_id,request_id,fingerprint,sealed,
                                    owner,cover,controller,received,due,tier)
            VALUES (:work_id,:link_id,:issuer,:message_id,:request_id,:fingerprint,:sealed,
                    :owner,:cover,:controller,:received,:due,:tier)
        """, item)

    def open_corrections(self, route, patient):
        return self.db.execute("""
            SELECT c.* FROM corrections c JOIN links l ON c.link_id=l.link_id
              JOIN approvals p ON l.link_id=p.link_id
            WHERE p.practice_id=? AND p.office_id=? AND l.practice_issuer=? AND l.ehr_issuer=?
              AND l.patient=? AND l.state IN ('active','identity_review') AND c.state='pending'
            ORDER BY c.received,c.work_id
        """, (route.practice_id, route.office_id, route.practice_issuer, route.ehr_issuer, patient)).fetchall()

    def due_corrections(self, route, now):
        return self.db.execute("""
            SELECT c.* FROM corrections c JOIN links l ON c.link_id=l.link_id
              JOIN approvals p ON l.link_id=p.link_id
            WHERE p.practice_id=? AND p.office_id=? AND l.practice_issuer=? AND l.ehr_issuer=?
              AND l.state IN ('active','identity_review') AND c.state='pending' AND c.due<=?
              AND NOT EXISTS (SELECT 1 FROM escalations e WHERE e.work_id=c.work_id)
        """, (route.practice_id, route.office_id, route.practice_issuer, route.ehr_issuer, now)).fetchall()

    def raise_work(self, work_id, recipient, raised):
        self.db.execute("INSERT INTO escalations VALUES (?,?,?)", (work_id, recipient, raised))

    def was_raised(self, work_id, recipient):
        return self.db.execute("SELECT 1 FROM escalations WHERE work_id=? AND recipient=?",
                               (work_id, recipient)).fetchone()

    def resolve_correction(self, work_id, message, actor, now, signature, audit):
        data = message["payload"]
        changed = self.db.execute("""
            UPDATE corrections SET state=?,reason=?,decider=?,decided=?,resolution=?,signature=?,audit=?
            WHERE work_id=? AND link_id=? AND state='pending'
              AND EXISTS (SELECT 1 FROM links l WHERE l.link_id=corrections.link_id AND l.state='active')
        """, (data["outcome"], data.get("decline_reason"), actor, now, message["message_id"], signature, audit,
              work_id, message["link_id"]))
        if changed.rowcount != 1:
            raise ApiFault(409, "stale_revision")

        self.enqueue(message)

    def signed_resolution(self, message, signature):
        return self.db.execute("""
            SELECT 1 FROM corrections WHERE link_id=? AND resolution=? AND signature=? AND state IN ('applied','declined')
        """, (message["link_id"], message["message_id"], signature)).fetchone()

    def items(self):
        return [dict(row) for row in self.db.execute("SELECT * FROM corrections")]

    def resolutions(self):
        messages = [json.loads(row[0]) for row in self.db.execute("SELECT content FROM notices")]
        return [m for m in messages if m["message_type"] == CORRECTION]

    def raised_to(self):
        return [r[0] for r in self.db.execute("SELECT recipient FROM escalations ORDER BY recipient")]


class CorrectionChart(PublicationChart):
    def __init__(self, issuer, schema):
        super().__init__(issuer, schema)
        self.proposals = {}
        self.outcomes = {}

    def request(self, key, proposed, *, source="ehr_staff_edit", fields=None):
        if key not in self.versions or self.states[key] not in ("active", "identity_review"):
            raise EhrRefusal("link_unknown")
        data = {"request_id": str(uuid4()), "fields": fields or sorted(proposed), "source": source}
        if proposed is not None:
            data["proposed"] = deepcopy(proposed)
        message = self._send(key, REQUEST, data)
        self.proposals[data["request_id"]] = deepcopy(message)
        return message

    def accept(self, notice):
        if notice.get("message_type") != CORRECTION:
            return super().accept(notice)
        key, mid = notice["link_id"], notice["message_id"]
        request = self.proposals[notice["payload"]["request_id"]]
        if (not load_validator(self.schema, DIGEST).is_valid(notice)
                or notice["issuer"] != self.route.practice_issuer or notice["link_id"] != request["link_id"]
                or notice["subject"] != request["subject"] or notice["correlation_id"] != request["message_id"]):
            raise EhrRefusal()
        if mid in self.receipts:
            original, ack = self.receipts[mid]
            if original != notice:
                raise EhrRefusal("version_content_conflict")
            return deepcopy(ack)
        ack = self._send(key, "message.ack", {"acked_message_id": mid, "result": "received"}, correlation_id=mid)
        self.receipts[mid] = deepcopy(notice), deepcopy(ack)
        self.outcomes[request["payload"]["request_id"]] = notice["payload"]["outcome"]
        return ack


class CorrectionTrial(PublicationTrial):
    def __init__(self, folder, schema):
        super().__init__(folder, schema)
        self.chart = CorrectionChart("chart-test", schema)
        self.now = 1769904000
        self.assignment = CorrectionRoute(self.grant.roster_id, "cover", "controller")

    def reopen(self):
        self.close()
        self.links = CorrectionJournal(self.path)

    def corrections(self, peer=None):
        return Corrections(self.publisher(peer), route=self.assignment, now=lambda: self.now)

    def set_value(self, doctype, ref, fields):
        # Exercise patients.update_patient, substituting only the two Frappe writes and readback.
        patient, _ = self.patient("practice", "patient-1")
        if doctype == "Registry Party":
            assert ref == patient["party_id"]
            patient.update(legal_name=json.loads(fields["legal_name_json"]), birth_date=fields["birth_date"])
        else:
            assert doctype == "Registry Patient Role" and ref == patient["patient_id"]
            assert set(fields) == {"revision_token"}
            patient.update(revision=fields["revision_token"])
        self.save(patient)

    @contextmanager
    def registry(self):
        frappe = SimpleNamespace(db=SimpleNamespace(set_value=self.set_value))
        with super().registry(), patch.dict("sys.modules", {"frappe": frappe}), patch.object(
            patients, "get_patient", lambda practice, patient: self.patient(practice, patient)[0],
        ):
            yield

    def supersede(self, key):
        with self.links.transaction():
            self.links.transition(self.links.entry(key), "superseded",
                                  {"issuer": "practice-test", "message_id": str(uuid4())},
                                  self.grant.roster_id, "duplicate_record")

    def seed_conflict(self, peer):
        # The EHR returned OC-1 as linked, but the registry already assigned OC-1 elsewhere.
        with self.links.transaction():
            self.links.db.execute("""
                INSERT INTO links(link_id,message_id,practice_issuer,practice_namespace,patient,
                                  ehr_issuer,ehr_namespace,target,state,mode,version)
                VALUES (?,?,'practice-test','openpractice','other-patient',?,'openchart','OC-1','active',
                        'link_existing',1)
            """, (str(uuid4()), str(uuid4()), peer.route.ehr_issuer))
