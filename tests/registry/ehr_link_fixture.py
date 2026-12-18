"""Synthetic EHR, session and SQLite link journal. No Frappe endpoint or EHR database access."""

from contextlib import contextmanager
from copy import deepcopy
from datetime import datetime, timezone
import json
from secrets import token_bytes
import sqlite3
from threading import Lock
from unicodedata import normalize
from uuid import uuid4

from open_practice.clinical_handoff import BillingSession, ClinicalLink, SCHEMA_SHA256
from open_practice import mock_openchart
from open_practice.ehr_contract import VERSION, EhrRefusal, load_validator
from open_practice.registry.context import RegistryGrant
from open_practice.registry.ehr_link import (
    CONTRACT, DIGEST, LINK_CAPABILITY, LinkRoute, PatientLinks, PeerAccess, RevisionRejected,
)
from open_practice.registry.tokens import RegistryTokens
from open_practice.registry.transport import ApiFault


def synthetic_legal_name(*, corrected=False):
    """Keep both given names when the EHR requests a family-name correction."""
    return {
        "given": ["Synthetic-Ana", "Synthetic-María"],
        "family": "Synthetic-Corrected" if corrected else "Synthetic-Example",
    }


class LinkJournal:
    """One isolated practice. Keep cross-references, confirmation and coded outcomes only."""

    def __init__(self, path):
        self.db = sqlite3.connect(path, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS approvals (
                link_id TEXT PRIMARY KEY, message_id TEXT UNIQUE NOT NULL,
                actor TEXT NOT NULL, comparison TEXT NOT NULL, confirmed_at TEXT NOT NULL,
                practice_id TEXT NOT NULL, office_id TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS link_attempts (
                seq INTEGER PRIMARY KEY, link_id TEXT UNIQUE NOT NULL,
                practice_issuer TEXT NOT NULL, patient TEXT NOT NULL, ehr_issuer TEXT NOT NULL,
                issued_at TEXT NOT NULL, binding TEXT NOT NULL, revision_rejected INTEGER NOT NULL DEFAULT 0
            );
            CREATE INDEX IF NOT EXISTS patient_attempts
              ON link_attempts(practice_issuer,patient,ehr_issuer,seq);
            CREATE TABLE IF NOT EXISTS links (
                link_id TEXT PRIMARY KEY, message_id TEXT UNIQUE NOT NULL,
                practice_issuer TEXT, practice_namespace TEXT, patient TEXT,
                ehr_issuer TEXT, ehr_namespace TEXT, target TEXT,
                state TEXT, mode TEXT,
                version INTEGER, resolver TEXT, review_id TEXT, reason TEXT
            );
            CREATE TABLE IF NOT EXISTS link_events (
                issuer TEXT NOT NULL, message_id TEXT NOT NULL, link_id TEXT NOT NULL,
                review_id TEXT, actor TEXT NOT NULL, reason TEXT NOT NULL, recorded_at TEXT NOT NULL,
                state TEXT NOT NULL, PRIMARY KEY (issuer, message_id)
            );
            CREATE TABLE IF NOT EXISTS dispatches (
                message_id TEXT PRIMARY KEY, link_id TEXT NOT NULL, version INTEGER NOT NULL,
                held INTEGER NOT NULL DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS received (
                issuer TEXT, message_id TEXT, digest TEXT, reply TEXT,
                PRIMARY KEY (issuer, message_id)
            );
            CREATE TABLE IF NOT EXISTS notices (
                message_id TEXT PRIMARY KEY, content TEXT NOT NULL, status TEXT NOT NULL,
                attempts INTEGER NOT NULL DEFAULT 0
            );
            CREATE UNIQUE INDEX IF NOT EXISTS active_patient
              ON links(practice_issuer, practice_namespace, patient, ehr_issuer) WHERE state='active';
            CREATE UNIQUE INDEX IF NOT EXISTS active_chart
              ON links(ehr_issuer, ehr_namespace, target, practice_issuer) WHERE state='active';
        """)

        # Old approvals lack a patient and peer key. Only the affected practice
        # must reconcile an unknown outcome before issuing further requests.
        self.unresolved_legacy = {row[0] for row in self.db.execute("""
            SELECT DISTINCT a.practice_id FROM approvals a
            LEFT JOIN link_attempts t USING(link_id)
            LEFT JOIN links l USING(link_id)
            WHERE t.link_id IS NULL AND l.link_id IS NULL
        """)}

    @contextmanager
    def transaction(self):
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            yield

    def rows(self):
        return [dict(row) for row in self.db.execute(
            "SELECT * FROM links JOIN approvals USING(link_id, message_id)"
        )]

    def entry(self, link_id):
        row = self.db.execute(
            "SELECT * FROM links JOIN approvals USING(link_id, message_id) WHERE link_id=?", (link_id,),
        ).fetchone()
        return dict(row) if row else None

    def conflict(self, row):
        return self.db.execute("""
            SELECT target FROM links WHERE state='active' AND practice_issuer=? AND ehr_issuer=?
              AND ((ehr_namespace=? AND target=?) OR (practice_namespace=? AND patient=?))
            ORDER BY (target=?) DESC LIMIT 1
        """, (row["practice_issuer"], row["ehr_issuer"], row["ehr_namespace"], row["target"],
              row["practice_namespace"], row["patient"], row["target"])).fetchone()

    def receipt(self, link_id, *, reply=None):
        row = self.db.execute("SELECT state FROM links WHERE link_id=?", (link_id,)).fetchone()
        return {"link_id": link_id, "status": row["state"]} if row else None

    def active(self, link_id):
        row = self.db.execute("SELECT * FROM links WHERE link_id=? AND state='active'", (link_id,)).fetchone()
        if row:
            return ClinicalLink(link_id, (row["practice_issuer"], row["practice_namespace"], row["patient"]),
                                (row["ehr_issuer"], row["ehr_namespace"], row["target"]))

    def reject_revision(self, link_id):
        self.db.execute("""
            UPDATE link_attempts SET revision_rejected=1
            WHERE link_id=? AND NOT EXISTS (SELECT 1 FROM links WHERE link_id=?)
        """, (link_id, link_id))

    def latest_attempt(self, route, patient_id):
        if route.practice_id in self.unresolved_legacy:
            raise EhrRefusal("version_content_conflict")
        return self.db.execute("""
            SELECT t.link_id, a.message_id, t.issued_at, t.binding,
                   l.link_id IS NULL AND NOT t.revision_rejected AS pending,
                   l.state IN ('identity_review','comparison_required') AS held
            FROM link_attempts t JOIN approvals a USING(link_id) LEFT JOIN links l USING(link_id)
            WHERE t.practice_issuer=? AND t.patient=? AND t.ehr_issuer=?
            ORDER BY t.seq DESC LIMIT 1
        """, (route.practice_issuer, patient_id, route.ehr_issuer)).fetchone()

    def approve(self, sent, actor, digest, ehr_issuer, binding):
        self.db.execute("INSERT INTO approvals VALUES (?,?,?,?,?,?,?)", (
            sent["link_id"], sent["message_id"], actor.roster_id, digest,
            datetime.now(timezone.utc).isoformat(), actor.practice_id, actor.office_id,
        ))
        self.db.execute("""
            INSERT INTO link_attempts (link_id,practice_issuer,patient,ehr_issuer,issued_at,binding)
            VALUES (?,?,?,?,?,?)
        """, (
            sent["link_id"], sent["issuer"], sent["subject"]["openpractice_patient"]["value"],
            ehr_issuer, sent["issued_at"], binding,
        ))

    def record(self, sent, reply, state):
        source = sent["subject"]["openpractice_patient"]
        target = reply["subject"].get("ehr_patient") or {}
        details = reply["payload"]
        review = details.get("review_id")
        reason = details.get("review_reason") or details.get("refuse_reason")
        resolver = "ehr" if review else None
        if state == "active":
            conflict = self.conflict({
                "practice_issuer": source["issuer"], "practice_namespace": source["namespace"],
                "patient": source["value"], "ehr_issuer": target["issuer"],
                "ehr_namespace": target["namespace"], "target": target["value"],
            })
            if conflict:
                state, resolver, review = "identity_review", "openpractice", str(uuid4())
                reason = ("second_active_link_same_issuer" if conflict["target"] == target["value"]
                          else "issuer_value_active_elsewhere")
        self.db.execute("INSERT INTO links VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)", (
            sent["link_id"], sent["message_id"], source["issuer"], source["namespace"], source["value"],
            reply["issuer"], target.get("namespace"), target.get("value"), state, sent["payload"]["mode"],
            sent["payload"]["demographic_version"],
            resolver, review, reason,
        ))
        return self.receipt(sent["link_id"])

    def transition(self, row, state, message, actor, reason):
        changed = self.db.execute("""
            UPDATE links SET state=?
            WHERE link_id=? AND state=? AND review_id IS ? AND resolver IS ?
        """, (state, row["link_id"], row["state"], row["review_id"], row["resolver"]))
        if changed.rowcount != 1:
            raise EhrRefusal("unauthorized")
        self.db.execute("INSERT INTO link_events VALUES (?,?,?,?,?,?,?,?)", (
            message["issuer"], message["message_id"], row["link_id"], row["review_id"],
            actor, reason, datetime.now(timezone.utc).isoformat(), state,
        ))

    def record_dispatch(self, message):
        self.db.execute("INSERT INTO dispatches (message_id, link_id, version) VALUES (?,?,?)",
                        (message["message_id"], message["link_id"], message["payload"]["demographic_version"]))

    def dispatched(self, key):
        return self.db.execute("SELECT * FROM dispatches WHERE message_id=?", (key,)).fetchone()

    def hold(self, row, message):
        data = message["payload"]
        self.db.execute("UPDATE dispatches SET held=1 WHERE message_id=?", (data["acked_message_id"],))
        self.db.execute("""
            UPDATE links SET review_id=?, resolver='ehr', reason=? WHERE link_id=? AND state='active'
        """, (data["review_id"], data["review_reason"], row["link_id"]))
        self.transition(self.entry(row["link_id"]), "identity_review", message, message["issuer"], data["review_reason"])

    def events(self):
        return [dict(row) for row in self.db.execute("SELECT * FROM link_events ORDER BY rowid")]

    def remember(self, message, digest, reply):
        self.db.execute("INSERT INTO received VALUES (?,?,?,?)", (
            message["issuer"], message["message_id"], digest, json.dumps(reply),
        ))

    def replay(self, message, digest):
        saved = self.db.execute("SELECT digest, reply FROM received WHERE issuer=? AND message_id=?",
                                (message["issuer"], message["message_id"])).fetchone()
        if saved:
            if digest != saved["digest"]:
                raise EhrRefusal("version_content_conflict")
            return json.loads(saved["reply"])

    def enqueue(self, message):
        self.db.execute("INSERT INTO notices (message_id, content, status) VALUES (?,?,'pending')",
                        (message["message_id"], json.dumps(message)))

    def dispatched_notice(self, message_id):
        changed = self.db.execute("UPDATE notices SET attempts=attempts+1 WHERE message_id=? AND status='pending'",
                                  (message_id,))
        if changed.rowcount != 1:
            raise EhrRefusal()

    def sent(self, message_id):
        row = self.db.execute("SELECT content FROM notices WHERE message_id=? AND attempts>0",
                              (message_id,)).fetchone()
        return json.loads(row["content"]) if row else None

    def pending(self, message_id):
        row = self.db.execute("SELECT content FROM notices WHERE message_id=? AND status='pending'",
                              (message_id,)).fetchone()
        return json.loads(row["content"]) if row else None

    def finish(self, message_id, status):
        self.db.execute("UPDATE notices SET status=? WHERE message_id=? AND status='pending'", (status, message_id))


def _name(value):
    return " ".join(normalize("NFKC", value).casefold().split())


def _triple(value):
    return value["issuer"], value["namespace"], value["value"]


class ChartDouble:
    """In-process openChart peer with an independent patient store and replay table."""

    def __init__(self, issuer, schema):
        self.route = LinkRoute("practice", "office", "practice-test", issuer)
        self.schema = schema
        self.patients = {"OC-1": {
            "issuer": issuer, "namespace": "openchart", "id": "OC-1", "revision": "rev-1",
            "name": "Synthetic-Ana Synthetic-María Synthetic-Example", "birth_date": "1990-04-07", "administrative_sex": "female",
        }}
        self.requests = []
        self.replies = {}
        self.exchange_lock = Lock()
        self.links = {}

    def access(self, patient_id):
        return PeerAccess(self.route, patient_id, "patient_link", "integration", CONTRACT, VERSION, DIGEST)

    def demographics(self, patient_id, target):
        if target not in self.patients:
            raise ApiFault(404, "not_found")
        return deepcopy(self.patients[target])

    def _decision(self, source, target, name, snapshot):
        for previous in self.links.values():
            if (target and previous.ehr_patient == (target["issuer"], target["namespace"], target["id"])
                    and previous.practice_patient[0] == source[0]):
                return "second_active_link_same_issuer"
        if any(previous.practice_patient == source for previous in self.links.values()):
            return "issuer_value_active_elsewhere"
        if target:
            if not target["birth_date"]:
                return "date_of_birth_empty"
            if _name(name) != _name(target["name"]) or snapshot["birth_date"] != target["birth_date"]:
                return "demographics_disagree"

    def exchange(self, message, *, if_match):
        # Serialize the replay lookup, precondition check and mutation as one
        # operation. A redelivery may already be waiting when the first commits.
        with self.exchange_lock:
            return self._exchange(message, if_match)

    def linked_demographics(self, patient_id, link_id, target):
        """Read both references and the chart from a single synthetic peer state."""
        with self.exchange_lock:
            expected = ClinicalLink(link_id, (self.route.practice_issuer, "openpractice", patient_id),
                                    (self.route.ehr_issuer, "openchart", target))
            if self.links.get(link_id) != expected:
                raise EhrRefusal()
            return self.demographics(patient_id, target)

    def read_result(self, patient_id, link_id, message_id):
        """Simulate authenticated replay from the peer's existing results only."""
        with self.exchange_lock:
            if message_id not in self.replies:
                return None
            request, reply = self.replies[message_id]
            if (request["link_id"] != link_id
                    or request["subject"]["openpractice_patient"]["value"] != patient_id):
                raise EhrRefusal()
            if reply is None:
                # The replay table holds a definitive precondition failure.
                # A missing message above is still an unknown outcome.
                raise RevisionRejected(link_id, message_id)
            return deepcopy(reply)

    def _exchange(self, message, if_match):
        validator = load_validator(self.schema, DIGEST)
        if not validator.is_valid(message) or message["message_type"] != "link.request":
            raise EhrRefusal()
        source = message["subject"]["openpractice_patient"]
        if (message["issuer"] != self.route.practice_issuer or source["issuer"] != self.route.practice_issuer
                or source["namespace"] != "openpractice"
                or self.access(source["value"]) != PeerAccess(
                    self.route, source["value"], "patient_link", "integration", CONTRACT, VERSION, DIGEST,
                )):
            raise EhrRefusal("unauthorized")
        identifier = message["message_id"]
        if identifier in self.replies:
            original, result = self.replies[identifier]
            if original != message:
                raise EhrRefusal("version_content_conflict")
            if result is None:
                raise RevisionRejected(message["link_id"], identifier)
            return deepcopy(result)

        payload = message["payload"]
        selected = message["subject"].get("ehr_patient")
        target = None
        if payload["mode"] == "link_existing":
            if not payload.get("confirmed_by") or not selected:
                raise EhrRefusal()
            target = self.demographics(source["value"], selected["value"])
            if (_triple(selected) != (target["issuer"], target["namespace"], target["id"])
                    or target["revision"] != if_match):
                self.replies[identifier] = (deepcopy(message), None)
                raise RevisionRejected(message["link_id"], identifier)
        elif selected or "confirmed_by" in payload or if_match is not None:
            raise EhrRefusal()

        snapshot = payload["snapshot"]
        legal = snapshot["legal_name"]
        name = " ".join(p for p in [*legal.get("given", []), legal.get("family"), legal.get("suffix")] if p)
        reason = self._decision(_triple(source), target, name, snapshot)
        self.requests.append(deepcopy(message))
        subject = deepcopy(message["subject"])
        if reason:
            outcome = {"result": "identity_review", "review_id": str(uuid4()), "review_reason": reason}
        else:
            if not target:
                key = "OC-" + str(uuid4())
                target = {
                    "id": key, "issuer": self.route.ehr_issuer, "namespace": "openchart", "revision": "rev-1",
                    "name": name, "birth_date": snapshot["birth_date"],
                    "administrative_sex": snapshot["administrative_sex"],
                }
                subject["ehr_patient"] = {"issuer": target["issuer"], "namespace": "openchart", "value": key}
            outcome = {"result": "linked", "applied_version": payload["demographic_version"]}
        result = {
            "message_type": "link.result", "message_id": str(uuid4()), "contract": CONTRACT,
            "contract_version": VERSION, "issuer": self.route.ehr_issuer, "correlation_id": identifier,
            "link_id": message["link_id"], "issued_at": datetime.now(timezone.utc).isoformat(),
            "subject": subject, "payload": outcome,
        }
        if not validator.is_valid(result):
            raise EhrRefusal()
        if not reason:
            if not selected:
                self.patients[key] = target
            self.links[message["link_id"]] = ClinicalLink(
                message["link_id"], _triple(source), _triple(subject["ehr_patient"]),
            )
        self.replies[identifier] = (deepcopy(message), deepcopy(result))
        return result


class LinkTrial:
    def __init__(self, folder, schema):
        self.schema = schema
        self.chart = ChartDouble("chart-test", schema)
        self.path = folder / "synthetic.sqlite"
        self.links = LinkJournal(self.path)
        self.tokens = RegistryTokens(token_bytes(32))
        self.user = "synthetic.registrar@example.invalid"
        self.grant = RegistryGrant(
            self.user, "registrar-1", "staff-1", "practice", "registrar", "human",
            frozenset({"patient.read", LINK_CAPABILITY}), frozenset({"office"}), True,
        )
        self.patients = {"patient-1": {
            "patient_id": "patient-1", "office_id": "office", "practice_id": "practice",
            "legal_name": synthetic_legal_name(),
            "birth_date": "1990-04-07", "administrative_sex": "female", "active": True,
            "revision": "revision-a", "guarantor": {"party_id": "never-send"},
            "coverages": [{"plan": "private"}], "notes": "never-send",
        }}
        self.version = 1

    def patient(self, practice, patient):
        return deepcopy(self.patients[patient]), self.version

    def service(self, peer=None):
        peer = peer or self.chart
        return PatientLinks(
            peer.route, session=lambda: (self.user, self.grant), patient=self.patient,
            peer=peer, journal=self.links, tokens=self.tokens, schema_path=self.schema,
        )

    def reopen(self):
        self.close()
        self.links = LinkJournal(self.path)

    def close(self):
        self.links.db.close()


class LinkedVisit(mock_openchart.MockClinicalPeer):
    """Publish one synthetic flu encounter under an independently recorded reciprocal link."""

    def __init__(self, trial, link_id):
        super().__init__("OC-MOCK-FLU-000001", True)
        self.trial = trial
        self.link_id = link_id

    def active_billing_session(self):
        link = self.trial.links.active(self.link_id)
        if link and self.trial.chart.links.get(self.link_id) == link:
            return BillingSession(link.ehr_patient[0], link, "billing", mock_openchart.CONTRACT, VERSION, SCHEMA_SHA256)

    def _publish(self, fixture):
        session = self.active_billing_session()
        if not session:
            raise EhrRefusal("permission_denied")
        link = session.link
        keys = ("issuer", "namespace", "value")
        return {
            **fixture, "issuer": session.issuer, "link_id": link.link_id, "message_id": str(uuid4()),
            "subject": {
                "openpractice_patient": dict(zip(keys, link.practice_patient, strict=True)),
                "ehr_patient": dict(zip(keys, link.ehr_patient, strict=True)),
            },
        }

    def capability(self):
        return self._publish(super().capability())

    def final_notification(self):
        return self._publish(super().final_notification())

    def read_facts(self, encounter_ref, *, purpose):
        return self._publish(super().read_facts(encounter_ref, purpose=purpose))
