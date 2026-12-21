"""Server-owned family intake queue for the isolated SQL portal.

Use inside Portal.command. The host resolves the practice and office and
supplies a verified principal or a separately authorized staff reference.
Persist only opaque form references. A match never creates portal access.
"""

import json
from dataclasses import asdict, dataclass

from .accounts import _references
from .family_intake import Answers, FamilyForm
from .workflows import digest, opaque, require


@dataclass(frozen=True)
class RegistryIntake:
    practice: str
    office: str

    def __post_init__(self):
        _references(self.practice, self.office)

    @staticmethod
    def install(db):
        """Opt-in synthetic site setup. Leave the MVP tables unchanged."""
        db.execute("""
            CREATE TABLE IF NOT EXISTS family_intake(
                receipt TEXT PRIMARY KEY, practice TEXT NOT NULL, office TEXT NOT NULL,
                actor TEXT NOT NULL, submission TEXT NOT NULL, position INTEGER NOT NULL,
                form TEXT NOT NULL, submitted INTEGER NOT NULL,
                patient TEXT, proof TEXT, reviewer TEXT, reviewed INTEGER,
                UNIQUE(practice,actor,submission,position),
                UNIQUE(practice,actor,submission,patient),
                UNIQUE(practice,proof)
            )
        """)
        # Existing isolated sites only accepted registration requests.
        columns = {r[1] for r in db.execute("PRAGMA table_info(family_intake)")}
        if "withdrawn" not in columns:
            db.execute("ALTER TABLE family_intake ADD COLUMN withdrawn INTEGER")
        if "purpose" not in columns:
            db.execute("ALTER TABLE family_intake ADD COLUMN purpose TEXT NOT NULL DEFAULT 'register'")
        db.execute("CREATE INDEX IF NOT EXISTS family_intake_pending "
                   "ON family_intake(practice,office,submitted,submission,position) WHERE patient IS NULL")

    def _enabled(self, api):
        api.one("SELECT 1 FROM practices WHERE id=? AND enabled=1", self.practice)

    def submit(self, api, principal, key, forms, *, purpose="register"):
        actor = api.identity_key(principal)
        self._enabled(api)
        _references(key)
        forms = tuple(forms)
        require(forms and all(type(form) is FamilyForm for form in forms))
        require(len({form.ref for form in forms}) == len(forms))
        require(sum(form.relationship == "self" for form in forms) <= 1)
        require(purpose == "register" or
                (purpose == "link" and len(forms) == 1 and forms[0].relationship == "self"))
        payload = [json.dumps(asdict(form), sort_keys=True) for form in forms]
        scope = self.practice, actor, digest(key)
        rows = api.sql("SELECT receipt,office,form,purpose FROM family_intake WHERE practice=? AND actor=? "
                       "AND submission=? ORDER BY position", *scope).fetchall()
        if rows:
            require(all(r["purpose"] == purpose for r in rows))
            require([(r["office"], r["form"]) for r in rows] == [(self.office, f) for f in payload])
            return tuple(r["receipt"] for r in rows)

        receipts = []
        for position, form in enumerate(payload):
            receipt = opaque()
            api.sql("INSERT INTO family_intake(receipt,office,practice,actor,submission,"
                    "position,form,submitted,purpose) "
                    "VALUES(?,?,?,?,?,?,?,?,?)", receipt, self.office, *scope, position, form, api.now, purpose)
            receipts.append(receipt)
        return tuple(receipts)

    def _reviewer(self, api, staff):
        self._enabled(api)
        api.one("SELECT 1 FROM grants WHERE actor=? AND practice=? AND office=? AND capability='review_intake'",
                staff, self.practice, self.office)

    def pending(self, api, staff, *, purpose="register"):
        self._reviewer(api, staff)
        require(purpose in ("register", "link"))
        rows = api.sql("SELECT receipt,form FROM family_intake WHERE practice=? AND office=? "
                       "AND patient IS NULL AND withdrawn IS NULL AND purpose=? ORDER BY submitted,submission,position",
                       self.practice, self.office, purpose)
        result = []
        for row in rows:
            form = json.loads(row["form"])
            member = FamilyForm(form["ref"], form["relationship"],
                                Answers(**form["defaults"]), Answers(**form["override"]))
            result.append((row["receipt"], member))
        return tuple(result)

    def match(self, api, staff, receipt, patient, *, evidence):
        """Record an independently verified registry match, never a delegation decision."""
        self._reviewer(api, staff)
        _references(evidence)
        person = api.patient(patient)
        require((person["practice"], person["office"]) == (self.practice, self.office))
        row = api.one("SELECT * FROM family_intake WHERE practice=? AND office=? AND receipt=? AND withdrawn IS NULL",
                      self.practice, self.office, receipt)
        proof = digest(evidence)
        require(proof != row["submission"])
        if row["patient"] is not None:
            require((patient, proof, staff) == (row["patient"], row["proof"], row["reviewer"]))
            return
        require(not api.sql("SELECT 1 FROM family_intake WHERE receipt=? OR (practice=? AND "
                            "(proof=? OR (actor=? AND submission=? AND patient=?)))",
                            evidence, self.practice, proof, row["actor"], row["submission"], patient).fetchone())
        api.sql("UPDATE family_intake SET patient=?,proof=?,reviewer=?,reviewed=? WHERE receipt=?",
                patient, proof, staff, api.now, receipt)
        api.audit(staff, patient, "intake", "matched")
