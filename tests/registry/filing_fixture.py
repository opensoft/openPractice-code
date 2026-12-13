"""SQLite port for a single synthetic registry desk. Shares LinkJournal's transaction."""

from dataclasses import asdict
import json

from open_practice.frozen_837p import load_frozen_json
from open_practice.registry.filing_review import FilingVisit
from ehr_link_fixture import LinkJournal


class FilingJournal(LinkJournal):
    def __init__(self, path):
        super().__init__(path)
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS visits(
              id TEXT PRIMARY KEY, visit_ref TEXT UNIQUE, charge_ref TEXT UNIQUE,
              binding TEXT NOT NULL, snapshot TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS roster(practice TEXT, office TEXT, ref TEXT, PRIMARY KEY(practice,office,ref));
            CREATE TABLE IF NOT EXISTS work(id TEXT PRIMARY KEY, body BLOB NOT NULL);
            CREATE TABLE IF NOT EXISTS work_versions(
              version INTEGER PRIMARY KEY AUTOINCREMENT, id TEXT NOT NULL, body BLOB NOT NULL);
            CREATE TABLE IF NOT EXISTS attestations(id TEXT PRIMARY KEY, body BLOB NOT NULL);
            CREATE TABLE IF NOT EXISTS alerts(id TEXT, recipient TEXT, kind TEXT, at TEXT, until TEXT);
            CREATE TABLE IF NOT EXISTS history(id TEXT, kind TEXT, actor TEXT, at TEXT);
            CREATE TABLE IF NOT EXISTS releases(id TEXT PRIMARY KEY, body TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS restricted(id TEXT PRIMARY KEY, body BLOB NOT NULL);
            CREATE TABLE IF NOT EXISTS transitions(id TEXT PRIMARY KEY, body TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS allocation(control INTEGER PRIMARY KEY AUTOINCREMENT);
        """)

    def seed(self, visit):
        clock = {"kind": "filing_deadline", "due_at": visit.deadline}
        snapshot = {
            "record_kind": "thread", "contract": "openpractice-thread", "contract_version": "1.0",
            "thread_id": visit.thread, "thread_type": "visit", "minted_under": "1.0",
            "minted_at": "2026-11-15T10:00:00Z", "minting_event": "booking", "station": "seen",
            "condition": "held", "station_entered_at": "2026-11-20T19:00:00Z", "owner_ref": visit.owner,
            "as_of": "2026-11-20T19:00:00Z", "clock": clock,
            "holds": [{
                "hold_id": visit.hold, "reason": "identity_review", "owner_ref": visit.owner,
                "release": {"link_id": visit.link, "review_id": visit.review, "visit_ref": visit.visit},
                "clock": clock,
            }],
        }
        self.db.execute("INSERT INTO visits VALUES (?,?,?,?,?)",
                        (visit.thread, visit.visit, visit.case, json.dumps(asdict(visit)), json.dumps(snapshot)))
        for ref in (visit.owner, visit.cover, visit.manager):
            self.db.execute("INSERT OR IGNORE INTO roster VALUES (?,?,?)", (visit.practice, visit.office, ref))

    def _one(self, query, key):
        row = self.db.execute(query, (key,)).fetchone()
        return row[0] if row else None

    def filing_visit(self, key):
        data = self._one("SELECT binding FROM visits WHERE id=?", key)
        return FilingVisit(**json.loads(data)) if data else None

    def active_member(self, practice, office, ref):
        return bool(self.db.execute(
            "SELECT 1 FROM roster WHERE practice=? AND office=? AND ref=?", (practice, office, ref),
        ).fetchone())

    def filing_thread(self, key):
        return json.loads(self._one("SELECT snapshot FROM visits WHERE id=?", key))

    def update(self, thread):
        self.db.execute("UPDATE visits SET snapshot=? WHERE id=?", (json.dumps(thread), thread["thread_id"]))

    def work(self, key):
        return self._one("SELECT body FROM work WHERE id=?", key)

    def latest_work(self, key):
        return self._one("SELECT body FROM work_versions WHERE id=? ORDER BY version DESC LIMIT 1", key)

    def save_work(self, key, data):
        self.db.execute("INSERT INTO work_versions(id,body) VALUES (?,?)", (key, data))
        self.db.execute("INSERT OR REPLACE INTO work VALUES (?,?)", (key, data))

    def decision(self, key):
        return self._one("SELECT body FROM attestations WHERE id=?", key)

    def record_decision(self, key, data):
        self.db.execute("INSERT INTO attestations VALUES (?,?)", (key, data))

    def event(self, key, code, actor, at):
        self.db.execute("INSERT INTO history VALUES (?,?,?,?)", (key, code, actor, at))

    def alert(self, key, recipient, code, at, until):
        self.db.execute("INSERT INTO alerts VALUES (?,?,?,?,?)", (key, recipient, code, at, until))

    def notices_for(self, practice, office, recipient):
        rows = self.db.execute(
            """SELECT id, kind FROM alerts WHERE rowid IN (
                SELECT MAX(rowid) FROM alerts WHERE recipient=? GROUP BY id
            ) ORDER BY rowid""", (recipient,),
        )
        for key, kind in rows:
            visit = self.filing_visit(key)
            if (visit.practice, visit.office) == (practice, office):
                yield key, kind

    def window_recorded(self, key, owner, at, until):
        return bool(self.db.execute(
            "SELECT 1 FROM alerts WHERE id=? AND recipient=? AND kind='cancel_window' AND at=? AND until=?",
            (key, owner, at, until),
        ).fetchone())

    def next_control(self):
        return self.db.execute("INSERT INTO allocation DEFAULT VALUES").lastrowid

    def snapshot(self, ref, data):
        self.db.execute("INSERT INTO restricted VALUES (?,?)", (ref, data))

    def restricted(self, ref):
        return self._one("SELECT body FROM restricted WHERE id=?", ref)

    def redacted(self, ref, data):
        self.db.execute("INSERT INTO releases VALUES (?,?)", (ref, json.dumps(data)))

    def billing(self, ref):
        return load_frozen_json(self._one("SELECT body FROM releases WHERE id=?", ref))

    def move(self, transition):
        thread = self.filing_thread(transition["thread_id"])
        hold, = thread.pop("holds")
        if (hold["hold_id"] != transition["release_hold_id"] or thread["station"] != transition["from_station"]
                or thread["condition"] != transition["from_condition"]):
            raise ValueError("The hold changed.")
        thread.update(condition=transition["to_condition"], station=transition["to_station"],
                      as_of=transition["recorded_at"], station_entered_at=transition["effective_at"])
        self.db.execute("INSERT INTO transitions VALUES (?,?)", (transition["transition_id"], json.dumps(transition)))
        self.update(thread)
