"""SQLite registry and in-process EHR. The only contacts here are synthetic."""

from contextlib import ExitStack, contextmanager
from copy import deepcopy
from dataclasses import replace
import json
from threading import local
from unittest.mock import patch
from uuid import uuid4

from open_practice.ehr_contract import EhrRefusal, load_validator, log_rejection, require_uuid
from open_practice.registry import contacts, privacy, same_person
from open_practice.registry.dated_versions import new_version
from open_practice.registry.ehr_link import DIGEST, _validate
from open_practice.registry.ehr_publication import Publications
from open_practice.registry.ehr_review import REVIEW_CAPABILITY
from open_practice.registry.patients import parse_changes
from ehr_link_fixture import LinkJournal, LinkTrial
from ehr_review_fixture import ReviewChart


class PublicationJournal(LinkJournal):
    def __init__(self, path):
        super().__init__(path)
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS people (
                practice TEXT, patient TEXT, data TEXT, version INTEGER, PRIMARY KEY(practice, patient)
            );
            CREATE TABLE IF NOT EXISTS policies (party TEXT, data TEXT);
            CREATE TABLE IF NOT EXISTS facts (patient TEXT, data TEXT);
            CREATE TABLE IF NOT EXISTS updates (
                message_id TEXT PRIMARY KEY, link_id TEXT, version INTEGER, sealed BLOB,
                state TEXT DEFAULT 'pending', attempts INTEGER DEFAULT 0, lease TEXT, expires INTEGER,
                owner TEXT NOT NULL, cause TEXT NOT NULL DEFAULT '', held_for TEXT,
                UNIQUE(link_id, version, cause)
            );
            CREATE TABLE IF NOT EXISTS changed_fields (
                practice TEXT, patient TEXT, version INTEGER, fields TEXT,
                PRIMARY KEY (practice, patient, version)
            );
            CREATE TABLE IF NOT EXISTS hold_work (
                link_id TEXT, review_id TEXT, versions TEXT, owner TEXT NOT NULL, resolution TEXT,
                PRIMARY KEY (link_id, review_id)
            );
            CREATE TABLE IF NOT EXISTS acknowledgments (
                message_id TEXT PRIMARY KEY, original TEXT, result TEXT, reason TEXT
            );
        """)

    def queue(self):
        return [dict(r) for r in self.db.execute("SELECT * FROM updates ORDER BY rowid")]

    def acks(self):
        return [dict(r) for r in self.db.execute("SELECT * FROM acknowledgments ORDER BY rowid")]

    def active_rows(self, route, patient):
        return self.db.execute("""
            SELECT * FROM links JOIN approvals USING(link_id,message_id)
            WHERE practice_id=? AND office_id=? AND practice_issuer=? AND patient=? AND state='active'
            ORDER BY links.rowid
        """, (route.practice_id, route.office_id, route.practice_issuer, patient)).fetchall()

    def completed(self, key, review):
        return bool(self.db.execute("""
            SELECT 1 FROM link_events WHERE link_id=? AND review_id=? AND state IN ('active','revoked','superseded')
        """, (key, review)).fetchone())

    def mark_held(self, key, review):
        self.db.execute("UPDATE updates SET held_for=? WHERE message_id=?", (review, key))

    def review_versions(self, row):
        rows = self.db.execute("""
            SELECT version,held_for FROM updates JOIN dispatches USING(message_id,link_id,version)
            WHERE link_id=? AND (held_for=? OR (held_for IS NULL AND state IN ('pending','sending','work')))
        """, (row["link_id"], row["review_id"])).fetchall()
        return ({r["version"] for r in rows if r["held_for"]},
                {r["version"] for r in rows if not r["held_for"]})

    def rejection(self, row):
        return self.db.execute("""
            SELECT 1 FROM hold_work WHERE link_id=? AND review_id=? AND resolution IS NULL
        """, (row["link_id"], row["review_id"])).fetchone()

    def reject(self, row, versions, owner):
        self.db.execute("INSERT INTO hold_work VALUES (?,?,?,?,NULL)",
                        (row["link_id"], row["review_id"], json.dumps(versions), owner))

    def close_rejection(self, row, reason):
        self.db.execute("""
            UPDATE hold_work SET resolution=? WHERE link_id=? AND review_id=? AND resolution IS NULL
        """, (reason, row["link_id"], row["review_id"]))

    def rejected_rows(self, route, patient):
        return self.db.execute("""
            SELECT l.* FROM links l JOIN approvals p USING(link_id,message_id)
              JOIN hold_work w USING(link_id,review_id)
            WHERE p.practice_id=? AND p.office_id=? AND l.practice_issuer=? AND l.patient=?
              AND l.state='identity_review' AND w.resolution IS NULL
        """, (route.practice_id, route.office_id, route.practice_issuer, patient)).fetchall()

    def changed_since(self, row, version):
        changes = self.db.execute("""
            SELECT fields FROM changed_fields WHERE practice=? AND patient=? AND version>?
        """, (row["practice_id"], row["patient"], version))
        return sorted({field for change in changes for field in json.loads(change["fields"])})

    def advance(self, practice, patient, expected, fields):
        updated = self.db.execute("""
            UPDATE people SET version=version+1 WHERE practice=? AND patient=? AND version=?
        """, (practice, patient, expected))
        if updated.rowcount != 1:
            raise EhrRefusal("version_content_conflict")

        self.db.execute("INSERT INTO changed_fields VALUES (?,?,?,?)",
                        (practice, patient, expected + 1, json.dumps(fields)))

    def enqueue_update(self, message, sealed, owner, cause):
        self.db.execute("INSERT INTO updates (message_id,link_id,version,sealed,owner,cause) VALUES (?,?,?,?,?,?)", (
            message["message_id"], message["link_id"], message["payload"]["demographic_version"], sealed, owner, cause,
        ))

    def block(self, row, version, owner):
        self.suppress(row["link_id"])
        self.db.execute("""
            INSERT INTO updates (message_id,link_id,version,state,owner) VALUES (?,?,?,'blocked',?)
        """, (str(uuid4()), row["link_id"], version, owner))

    def suppress(self, key):
        self.db.execute("""
            UPDATE updates SET state='suppressed',lease=NULL WHERE link_id=? AND state IN ('pending','sending','work')
        """, (key,))

    def transition(self, row, state, message, actor, reason):
        super().transition(row, state, message, actor, reason)
        if state in ("revoked", "superseded"):
            self.suppress(row["link_id"])
            self.close_rejection(row, state)

    def ready(self, route, limit):
        return [row[0] for row in self.db.execute("""
            SELECT u.message_id FROM updates u
              JOIN links l ON l.link_id=u.link_id
              JOIN approvals p ON p.link_id=l.link_id
            WHERE p.practice_id=? AND p.office_id=? AND l.practice_issuer=? AND l.ehr_issuer=?
              AND l.state='active' AND (u.state='pending' OR (u.state='sending' AND u.expires<=unixepoch()))
            ORDER BY u.rowid LIMIT ?
        """, (route.practice_id, route.office_id, route.practice_issuer, route.ehr_issuer, limit))]

    def available(self, key):
        return self.db.execute("""
            SELECT * FROM updates WHERE message_id=? AND
              (state='pending' OR (state='sending' AND expires<=unixepoch()))
        """, (key,)).fetchone()

    def reserve(self, message, attempt):
        self.db.execute("""
            UPDATE updates SET attempts=attempts+1, state='sending', lease=?, expires=unixepoch()+30
            WHERE message_id=?
        """, (attempt, message["message_id"]))

    def owns(self, key, attempt):
        return bool(self.db.execute("""
            SELECT 1 FROM updates WHERE message_id=? AND lease=? AND state='sending' AND expires>unixepoch()
        """, (key, attempt)).fetchone())

    def attempted(self, key):
        return self.db.execute("""
            SELECT * FROM updates JOIN dispatches USING(message_id,link_id,version) WHERE message_id=?
        """, (key,)).fetchone()

    def exhaust(self, key):
        self.db.execute("UPDATE updates SET state='work',lease=NULL WHERE message_id=?", (key,))

    def failed(self, key, attempt, limit):
        self.db.execute("""
            UPDATE updates SET state=CASE WHEN attempts>=? THEN 'work' ELSE 'pending' END, lease=NULL
            WHERE message_id=? AND lease=? AND state='sending'
        """, (limit, key, attempt))
        return self.db.execute("SELECT state FROM updates WHERE message_id=?", (key,)).fetchone()["state"]

    def acknowledge(self, message):
        body = message["payload"]
        key = body["acked_message_id"]
        self.db.execute("INSERT INTO acknowledgments VALUES (?,?,?,?)", (
            message["message_id"], key, body["result"], body.get("reject_reason") or body.get("review_reason"),
        ))
        self.db.execute("""
            UPDATE updates SET state='acknowledged', lease=NULL WHERE message_id=? AND state!='suppressed'
        """, (key,))

    def alerts(self, practice, office, patient):
        rows = self.db.execute("""
            SELECT DISTINCT ehr_issuer, u.version, u.owner, l.link_id, u.held_for AS review_id,
                CASE WHEN a.result IN ('rejected','identity_review') THEN a.result ELSE u.state END AS result,
                a.reason
            FROM updates u JOIN links l ON l.link_id=u.link_id
              JOIN approvals p ON p.link_id=l.link_id
              LEFT JOIN acknowledgments a ON a.original=u.message_id
            WHERE p.practice_id=? AND p.office_id=? AND l.patient=? AND
              (u.state IN ('work','blocked') OR a.result='rejected' OR
                (a.result='identity_review' AND l.state='identity_review' AND u.held_for=l.review_id
                 AND NOT EXISTS (SELECT 1 FROM hold_work w WHERE w.link_id=l.link_id AND w.review_id=l.review_id)))
            UNION ALL
            SELECT l.ehr_issuer, pt.version, w.owner, l.link_id, w.review_id,
                   'hold_rejected', 'date_of_birth_not_confirmed'
            FROM hold_work w JOIN links l USING(link_id,review_id) JOIN approvals p USING(link_id,message_id)
              JOIN people pt ON pt.patient=l.patient AND pt.practice=p.practice_id
            WHERE p.practice_id=? AND p.office_id=? AND l.patient=?
              AND l.state='identity_review' AND w.resolution IS NULL
            ORDER BY 2
        """, (practice, office, patient) * 2)
        return [{k: r[k] for k in r.keys() if k not in ("link_id", "review_id") or r["result"] == "hold_rejected"}
                for r in rows]


class PublicationChart(ReviewChart):
    def __init__(self, issuer, schema):
        super().__init__(issuer, schema)
        self.updates = []
        self.versions = {}
        self.accepted = {}
        self.holds = {}
        self.retained = {}
        self.comparisons = {}
        self.reviewer = "chart-reviewer"

    def exchange(self, message, *, if_match):
        response = super().exchange(message, if_match=if_match)
        key = message["link_id"]
        if response["payload"]["result"] == "linked" and key not in self.versions:
            self.versions[key] = response["payload"]["applied_version"]
            self.applied[key] = deepcopy(message["payload"]["snapshot"])
        return response

    def resolve(self, key, outcome):
        notice = super().resolve(key, outcome)
        if outcome == "confirmed":
            self.versions[key] = notice["payload"]["applied_version"]
        return notice

    def compare(self, key):
        if self.states[key] != "identity_review" or key not in self.holds or not self.reviewer:
            raise EhrRefusal("unauthorized")
        held = self.holds[key]
        version = max(held["versions"])
        ticket = {"id": str(uuid4()), "version": version, "review": held["review"], "link_id": key}
        self.comparisons[ticket["id"]] = deepcopy(ticket), self.reviewer, deepcopy(held["versions"][version])
        return ticket

    def decide(self, ticket, outcome):
        # Confirm only the record frozen at comparison, even after a new version arrives.
        saved = self.comparisons.get(ticket["id"])
        key = ticket["link_id"]
        held = self.holds.get(key)
        if (not saved or ticket != saved[0] or self.reviewer != saved[1] or not held
                or held["review"] != ticket["review"] or self.states[key] != "identity_review"
                or outcome not in ("confirm", "reject")):
            raise EhrRefusal("unauthorized")
        version = ticket["version"]
        if saved[2] != held["versions"][version]:
            raise EhrRefusal("version_content_conflict")
        if outcome == "confirm":
            notice = self._send(key, "link.review_resolved", {
                "review_id": held["review"], "resolved_by": self.reviewer,
                "outcome": "confirmed", "applied_version": version,
            })
            self.applied[key] = deepcopy(saved[2])
            self.versions[key] = version
            self._release_through(key, version)
            for newer, item in held["versions"].items():
                if newer > version:
                    self.retained.setdefault(key, {})[newer] = set(item["confidential_communication"]["restrictions"])
        else:
            notice = self._send(key, "demographics.hold_rejected", {
                "review_id": held["review"], "held_versions": sorted(held["versions"]),
                "reason": "date_of_birth_not_confirmed",
            })
            for rejected in held["versions"]:
                self.retained.get(key, {}).pop(rejected, None)
        self.links[key] = held["link"]
        self.states[key] = "active"
        self.decisions[key] = deepcopy(notice)
        self._forget_hold(key)
        return notice

    def _release_through(self, key, version):
        pending = self.retained.get(key, {})
        self.retained[key] = {v: flags for v, flags in pending.items() if v > version}

    def _forget_hold(self, key):
        self.holds.pop(key, None)
        self.comparisons = {k: v for k, v in self.comparisons.items() if v[0]["link_id"] != key}

    def _end(self, key):
        super()._end(key)
        if key in self.holds:
            for version, item in self.holds[key]["versions"].items():
                self.retained.setdefault(key, {})[version] = set(item["confidential_communication"]["restrictions"])
            self._forget_hold(key)

    def _publication_route(self, message):
        # This contract double represents an admitted peer. A refusal still needs
        # a known return route and usable correlation values from this delivery.
        if not isinstance(message, dict) or message.get("message_type") != "demographics.updated":
            raise EhrRefusal()
        key, mid = message.get("link_id"), message.get("message_id")
        require_uuid(key)
        require_uuid(mid)
        origin = self.origins.get(key)
        if (not origin or message.get("issuer") != self.route.practice_issuer
                or message.get("contract") != origin["contract"] or message.get("subject") != origin["subject"]):
            raise EhrRefusal("unauthorized")
        payload = message.get("payload")
        version = payload.get("demographic_version") if isinstance(payload, dict) else None
        if type(version) is not int or version < 1:
            raise EhrRefusal()
        return key, mid, version

    def publish(self, message):
        validator = load_validator(self.schema, DIGEST)
        key, mid, version = self._publication_route(message)
        try:
            _validate(validator, message, "demographics.updated")
        except EhrRefusal as error:
            result = {"result": "rejected", "reject_reason": error.code}
            log_rejection(mid, key, error.code)
        else:
            self.updates.append(deepcopy(message))
            result = self._apply(key, mid, version, message["payload"]["snapshot"])
        return self._send(key, "demographics.ack", {
            "acked_message_id": mid, "demographic_version": version, **result,
        }, correlation_id=mid)

    def _apply(self, key, mid, version, snapshot):
        if self.states[key] in ("revoked", "superseded"):
            return {"result": "rejected", "reject_reason": "link_" + self.states[key]}
        if mid in self.accepted:
            if self.accepted[mid] != (key, version, snapshot):
                return {"result": "rejected", "reject_reason": "version_content_conflict"}
            return {"result": "duplicate"}
        if version < self.versions[key]:
            return {"result": "stale"}
        if version == self.versions[key]:
            if self.applied[key] != snapshot:
                return {"result": "rejected", "reject_reason": "version_content_conflict"}
            return {"result": "duplicate"}
        if key in self.holds or snapshot["birth_date"] != self.applied[key]["birth_date"]:
            hold = self.holds.setdefault(key, {"review": str(uuid4()), "versions": {}, "link": self.links.get(key)})
            if version in hold["versions"] and hold["versions"][version] != snapshot:
                return {"result": "rejected", "reject_reason": "version_content_conflict"}
            self.states[key] = "identity_review"
            self.links.pop(key, None)
            hold["versions"][version] = deepcopy(snapshot)
            return {"result": "identity_review", "review_id": hold["review"],
                    "review_reason": "date_of_birth_change_held"}
        self.versions[key] = version
        self.applied[key] = deepcopy(snapshot)
        self._release_through(key, version)
        self.accepted[mid] = key, version, deepcopy(snapshot)
        return {"result": "applied"}

    def destination(self, key, channel):
        snapshot = self.applied[key]
        config = snapshot["confidential_communication"]
        kind = privacy.CHANNELS[channel]

        def contact(value):
            if kind == "postal_address":
                return {**value, "region": value.get("state", "")}
            if kind == "email":
                return {"address": value["value"]}
            return {"number": value["value"], "use": value["use"], "preferred": value["preferred"]}

        if kind == "postal_address":
            ordinary = [contact(value) for value in snapshot["address"]]
            alternate = config.get("alternate_address")
        else:
            ordinary = [contact(value) for value in snapshot["telecom"] if value["system"] == kind]
            alternate = next((v for v in config.get("alternate_telecom", []) if v["system"] == kind), None)
        held = self.holds.get(key, {}).get("versions", {})
        extra = {code for item in held.values() for code in item["confidential_communication"]["restrictions"]}
        for flags in self.retained.get(key, {}).values():
            extra.update(flags)
        policy = {"restrictions": config["restrictions"],
                  "alternate_channels": {kind: contact(alternate)} if alternate else {}}
        return privacy.choose_destination("patient", channel, [policy], ordinary, day="2026-02-01",
                                          home_addresses=[v for v in ordinary if v.get("use") == "home"],
                                          inherited_restrictions=extra)


class PublicationTrial(LinkTrial):
    day = "2026-02-01"

    @property
    def links(self):
        # Staff edits, contact projection and link lookups share the worker's transaction.
        return self.session.journal

    @links.setter
    def links(self, journal):
        self.session.journal = journal

    def __init__(self, folder, schema):
        self.session = local()
        super().__init__(folder, schema)
        self.reopen()
        self.chart = PublicationChart("chart-test", schema)
        self.grant = replace(self.grant, capabilities=self.grant.capabilities | {
            "patient.update", "patient.contact.update", "patient.communication.update", "patient.lifecycle",
            REVIEW_CAPABILITY,
        })
        self.patients["patient-1"].update(
            party_id="party-1", preferred_language="es", gender_identity="Synthetic", pronouns="she",
            balance="never-send",
        )
        self.links.db.execute("INSERT INTO people VALUES ('practice','patient-1',?,1)",
                              (json.dumps(self.patients["patient-1"]),))
        for kind, values, start, end in (
            ("postal_address", self.address("1 Synthetic Way"), "2026-01-01", None),
            ("phone", {"use": "mobile", "number": "303-555-0100", "preferred": True}, "2026-01-01", None),
            ("email", {"address": "synthetic.person@example.invalid"}, "2026-01-01", None),
            ("email", {"address": "synthetic.never-send@example.invalid"}, "2025-12-01", "2026-01-31"),
            ("email", {"address": "synthetic.future-never-send@example.invalid"}, "2026-02-15", None),
        ):
            self.append(self.patients["patient-1"], new_version(
                [], kind, kind + start, start, end, active=True, values=contacts.parse_values(kind, values),
            ))
        self.directive("party-1", ["no_home_mail", "no_voicemail"], {
            "postal_address": self.address("Synthetic PO Box 123", "mailing"),
            "email": {"address": "synthetic.alternate@example.invalid"},
        })
        self.directive("party-1", ["no_email"], {}, exempt=True)
        self.directive("linked-party", ["no_text_messages"], {"email": {"address": "synthetic.never-send@example.invalid"}})

    def reopen(self):
        self.close()
        self.links = PublicationJournal(self.path)

    @staticmethod
    def address(line, use="home"):
        return {"lines": [line], "use": use, "city": "Denver", "region": "CO", "country": "US",
                "postal_code": "80202", "preferred": True}

    def directive(self, party, codes, alternates, *, exempt=False):
        item = {"restrictions": codes, "alternate_channels": alternates, "source_ref": "never-send"}
        if exempt:
            item["role_exception"] = {"role": "patient", "effective_on": self.day, "effective_through": self.day}
        row = new_version(
            [], privacy.KIND, uuid4().hex, "2026-01-01", None, active=True, values=privacy.parse_instruction(item),
        )
        self.links.db.execute("INSERT INTO policies VALUES (?,?)", (party, json.dumps(row)))

    def policies(self, practice, party):
        assert practice == "practice"
        return [json.loads(row["data"]) for row in self.links.db.execute(
            "SELECT data FROM policies WHERE party=?", (party,)
        )]

    def append(self, patient, row):
        self.links.db.execute("INSERT INTO facts VALUES (?,?)", (patient["patient_id"], json.dumps(row)))

    def load(self, patient):
        return [json.loads(row["data"]) for row in self.links.db.execute(
            "SELECT data FROM facts WHERE patient=?", (patient["patient_id"],)
        )]

    @contextmanager
    def registry(self):
        # Replace the Frappe storage calls only. Exercise the actual dated
        # projection, preference, role-exception and same-person privacy logic.
        with ExitStack() as stack:
            stack.enter_context(patch.object(contacts, "_load", self.load))
            stack.enter_context(patch.object(contacts, "_append", self.append))
            stack.enter_context(patch.object(privacy, "_versions", self.policies))
            stack.enter_context(patch.object(same_person, "protected_members", lambda _, party: {party, "linked-party"}))
            yield

    def patient(self, practice, patient):
        row = self.links.db.execute("SELECT data, version FROM people WHERE practice=? AND patient=?",
                                    (practice, patient)).fetchone()
        return json.loads(row["data"]), row["version"]

    def service(self, peer=None):
        service = super().service(peer)
        service.as_of = lambda: self.day
        return service

    def link(self, peer):
        service = self.service(peer)
        view = service.preview({"patient_id": "patient-1", "mode": "link_existing", "ehr_patient_id": "OC-1"})
        return service.confirm({"comparison": view["comparison"], "confirmed": True})["link_id"]

    def publisher(self, peer=None):
        return Publications(self.service(peer), max_attempts=3, owner_roster="staff-followup")

    def save(self, patient):
        self.links.db.execute("UPDATE people SET data=? WHERE practice=? AND patient=?",
                              (json.dumps(patient), patient["practice_id"], patient["patient_id"]))

    def edit(self, changes):
        def write(patient):
            self.save({**patient, **parse_changes(changes)})
        self.publisher().edit("patient-1", "patient.update", write)

    def deactivate(self):
        self.publisher().edit("patient-1", "patient.lifecycle", lambda patient: self.save(
            {**patient, "active": False, "deactivation_reason": "deceased"},
        ))

    def move(self, line, use="home"):
        def write(patient):
            return contacts.change(
                patient, fact_kind="postal_address", action="revise", fact_id="postal_address2026-01-01",
                effective_on=self.day, values=self.address(line, use),
            )
        return self.publisher().edit("patient-1", "patient.contact.update", write)

    def deliver_last(self):
        return self.publisher().deliver(self.links.queue()[-1]["message_id"])
