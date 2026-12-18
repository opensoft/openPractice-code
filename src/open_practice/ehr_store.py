"""Frappe MariaDB backend for the clinical ledger. All writes join the caller's transaction."""

import re
from contextlib import contextmanager
from dataclasses import dataclass

# Fixed identifiers only. Every key compared by the adapters is case sensitive.
_TABLES = {
    "fact_history": """scope CHAR(64), ref CHAR(64), resource CHAR(64), encounter CHAR(64),
        previous CHAR(64), content CHAR(64), retired INT DEFAULT 0, withdrawn INT DEFAULT 0,
        active_marker INT AS (IF(retired=0,1,NULL)) PERSISTENT,
        PRIMARY KEY(scope,ref), UNIQUE(scope,resource,active_marker), UNIQUE(scope,previous), KEY(scope,encounter)""",
    "pending": "scope CHAR(64), nonce CHAR(32) PRIMARY KEY, encounter CHAR(64)",
    "provisional": "nonce CHAR(32), ref CHAR(64), PRIMARY KEY(nonce,ref)",
    "evidence": "scope CHAR(64), revision CHAR(64), ref CHAR(64), PRIMARY KEY(scope,revision,ref), KEY(scope,ref)",
    "received_versions": "scope CHAR(64),ref CHAR(64),resource CHAR(64),ordinal TEXT,PRIMARY KEY(scope,ref),KEY(scope,resource)",
    "pending_edges": "scope CHAR(64),ref CHAR(64),previous CHAR(64),PRIMARY KEY(scope,ref),UNIQUE(scope,previous)",
    "pending_deliveries": "issuer CHAR(64),event CHAR(36),content CHAR(64),PRIMARY KEY(issuer,event)",
    "receipts": "issuer CHAR(64),event CHAR(36),content CHAR(64),outcome TEXT,accepted VARCHAR(48),PRIMARY KEY(issuer,event)",
    "correction_targets": """scope CHAR(64),ref CHAR(64),issuer CHAR(64),event CHAR(36),
        successor CHAR(64),digest CHAR(64),PRIMARY KEY(scope,ref,issuer,event)""",
    "withdrawal_targets": """scope CHAR(64),ref CHAR(64),issuer CHAR(64),event CHAR(36),
        digest CHAR(64),reason VARCHAR(16),proof CHAR(64),PRIMARY KEY(scope,ref,issuer,event)""",
    "withdrawal_choices": """submission CHAR(64),charge CHAR(64),choice VARCHAR(8) NOT NULL,
        reason VARCHAR(16) NOT NULL,basis MEDIUMTEXT NOT NULL,PRIMARY KEY(submission,charge)""",
    "correction_requests": """submission CHAR(64),charge CHAR(64),login CHAR(64),actor CHAR(64),
        upload_digest CHAR(64),work CHAR(64),proof CHAR(64),requested VARCHAR(48),PRIMARY KEY(submission,charge)""",
    "reason_counts": "tenant CHAR(64),day CHAR(10),total BIGINT,PRIMARY KEY(tenant,day)",
    "unresolved_withdrawals": "scope CHAR(64),ref CHAR(64),PRIMARY KEY(scope,ref)",
    "read_requests": "scope CHAR(64),nonce CHAR(32),PRIMARY KEY(scope,nonce)",
    "deliveries": "scope CHAR(64),event CHAR(36),message_id CHAR(36) UNIQUE,issued_at VARCHAR(48),checksum CHAR(64),PRIMARY KEY(scope,event)",
}
_DELIVERY = (
    "cause CHAR(36) NOT NULL DEFAULT ''", "route_key CHAR(64)", "state VARCHAR(16) NOT NULL DEFAULT 'pending'",
    "attempts INT NOT NULL DEFAULT 0", "lease CHAR(36)", "expires BIGINT",
    "dispatched INT NOT NULL DEFAULT 0", "held_for CHAR(36)", "owner VARCHAR(140)",
)
_EXTRA = {
    "patient_correction": """work_id CHAR(36) PRIMARY KEY, link_id CHAR(36) NOT NULL,
        route_key CHAR(64) NOT NULL, request_key CHAR(64) NOT NULL UNIQUE,
        state VARCHAR(24) NOT NULL, due BIGINT NOT NULL, raised INT NOT NULL,
        resolution CHAR(36) UNIQUE, delivery VARCHAR(16), checked_at BIGINT NOT NULL DEFAULT 0,
        evidence MEDIUMTEXT NOT NULL,
        KEY(link_id,state), KEY(route_key,state,raised,due)""",
    "patient_review_receipt": """message_id CHAR(36) PRIMARY KEY, link_id CHAR(36) NOT NULL,
        evidence MEDIUMTEXT NOT NULL""",
    "patient_update_receipt": """message_id CHAR(36) PRIMARY KEY, original CHAR(36) NOT NULL,
        digest CHAR(64) NOT NULL, result VARCHAR(24) NOT NULL, reason VARCHAR(80), review_id CHAR(36)""",
    "registry_link_index": """patient_key CHAR(64) NOT NULL, link_id CHAR(36) PRIMARY KEY, KEY(patient_key)""",
    "patient_projection": """patient_key CHAR(64) PRIMARY KEY, ordinal BIGINT NOT NULL,
        fingerprint CHAR(64) NOT NULL""",
    "patient_link_outbox": """message_id CHAR(36) PRIMARY KEY, link_id CHAR(36) NOT NULL,
        ordinal BIGINT NOT NULL, sealed MEDIUMTEXT NOT NULL, """ + ", ".join(_DELIVERY) + ", CONSTRAINT ehr_update_cause UNIQUE(link_id,ordinal,cause)",
    "patient_link_hold": "target_key CHAR(64) PRIMARY KEY, link_id CHAR(36) NOT NULL UNIQUE",
    "patient_link_guard": "pair CHAR(64) PRIMARY KEY, key_tag CHAR(64) NOT NULL",
    "patient_link": """seq BIGINT AUTO_INCREMENT PRIMARY KEY,
        pair CHAR(64) NOT NULL, patient_key CHAR(64) NOT NULL, link_id CHAR(36) NOT NULL UNIQUE,
        request_id CHAR(36) NOT NULL UNIQUE, result_key CHAR(64) UNIQUE,
        state VARCHAR(24) NOT NULL, evidence MEDIUMTEXT NOT NULL,
        active_patient CHAR(64) UNIQUE, active_target CHAR(64) UNIQUE,
        CHECK ((active_patient IS NULL) = (active_target IS NULL)),
        CHECK (active_patient IS NULL OR (state='active' AND active_patient=patient_key)),
        KEY(pair,patient_key,seq)""",
    "control": """pair CHAR(64) PRIMARY KEY, revision CHAR(64) NOT NULL, record_json LONGTEXT NOT NULL,
        incompatible INT NOT NULL DEFAULT 0""",
    "staged": "pair CHAR(64) PRIMARY KEY, revision CHAR(64) NOT NULL, proof LONGTEXT NOT NULL",
    "aborts": "revision CHAR(64) PRIMARY KEY, prior CHAR(64), recorded BIGINT, actor CHAR(64)",
    "withdrawal_review": """scope CHAR(64),ref CHAR(64),event CHAR(36),content CHAR(64),
        actor CHAR(64),evidence CHAR(36),resolved BIGINT,PRIMARY KEY(scope,ref,event)""",
    "final_reviews": """issuer CHAR(64),event CHAR(36),scope CHAR(64) NOT NULL,content CHAR(64) NOT NULL,
        encounter CHAR(64) NOT NULL,targets MEDIUMTEXT NOT NULL,route_key CHAR(64) NOT NULL,
        proof CHAR(64) NOT NULL,assessed CHAR(32) NOT NULL DEFAULT '',due BIGINT NOT NULL,PRIMARY KEY(issuer,event),
        KEY(due,issuer,event),KEY(scope,encounter)""",
    "expired_corrections": """issuer CHAR(64),event CHAR(36),content CHAR(64),revision CHAR(64),
        PRIMARY KEY(issuer,event)""",
    "outbox": """seq BIGINT AUTO_INCREMENT PRIMARY KEY, pair CHAR(64), scope CHAR(64),
        message_id CHAR(36) UNIQUE, source_event CHAR(36), wire_version CHAR(3),
        binding CHAR(64), envelope MEDIUMTEXT, status VARCHAR(16), attempts INT DEFAULT 0,
        next_due BIGINT, lease CHAR(36), last_code VARCHAR(40), accepted BIGINT,
        UNIQUE(scope,source_event), KEY(pair,status,next_due)""",
    "encounters": """scope CHAR(64), encounter CHAR(64), snapshot MEDIUMTEXT,
        PRIMARY KEY(scope,encounter)""",
    "events": """scope CHAR(64),source_event CHAR(36),intent CHAR(64),message_id CHAR(36),
        PRIMARY KEY(scope,source_event)""",
    "revoked": "pair CHAR(64),uid CHAR(36),effective_end BIGINT,PRIMARY KEY(pair,uid)",
    "links": """issuer CHAR(64),event CHAR(36),uid CHAR(36),digest CHAR(64),body MEDIUMTEXT,
        state VARCHAR(12),due BIGINT,PRIMARY KEY(issuer,event),KEY(state,due)""",
    "audit": """revision CHAR(64) PRIMARY KEY, pair CHAR(64), phase VARCHAR(12), recorded BIGINT, proof LONGTEXT""",
}
_NAME = re.compile(r"\b(" + "|".join(_TABLES) + r")\b")


def install_tables():
    import frappe

    if frappe.conf.get("ehr_exchange"):
        create_tables()


def create_tables():
    """Also used to bootstrap an explicitly isolated, unbound QA pair."""
    import frappe

    for name, columns in {**_TABLES, **_EXTRA}.items():
        frappe.db.sql_ddl(
            f"CREATE TABLE IF NOT EXISTS ehr_{name} ({columns}) ENGINE=InnoDB DEFAULT CHARSET=ascii COLLATE=ascii_bin"
        )
    # Legacy resolved exceptions predate every new challenge (sequence zero).
    frappe.db.sql_ddl("ALTER TABLE ehr_withdrawal_review "
                      "ADD COLUMN IF NOT EXISTS resolution_seq BIGINT NOT NULL DEFAULT 0, "
                      "ADD INDEX IF NOT EXISTS ehr_resolution_order (scope,resolution_seq)")
    # Existing registry links become eligible for their first calendar check.
    frappe.db.sql_ddl("ALTER TABLE ehr_registry_link_index "
                      "ADD COLUMN IF NOT EXISTS calendar_due BIGINT NOT NULL DEFAULT 0, "
                      "ADD COLUMN IF NOT EXISTS calendar_route CHAR(64), "
                      "ADD INDEX IF NOT EXISTS ehr_calendar_due (calendar_route,calendar_due,link_id)")
    # Existing sealed recovery updates retain their message id and bytes.
    frappe.db.sql_ddl("ALTER TABLE ehr_patient_link_outbox " + ", ".join(
        "ADD COLUMN IF NOT EXISTS " + column for column in _DELIVERY
    ))
    frappe.db.sql_ddl("CREATE INDEX IF NOT EXISTS ehr_resolution_ready "
                      "ON ehr_patient_correction(route_key,delivery,checked_at,due,work_id)")
    # Original MariaDB unique index was auto-named for its first column.
    # A review can explicitly require another message at the same ordinal.
    frappe.db.sql_ddl("ALTER TABLE ehr_patient_link_outbox "
                      "ADD UNIQUE INDEX IF NOT EXISTS ehr_update_cause (link_id,ordinal,cause), "
                      "DROP INDEX IF EXISTS link_id")
    frappe.db.sql_ddl("CREATE INDEX IF NOT EXISTS ehr_ack_original ON ehr_patient_update_receipt(original,review_id)")
    frappe.db.sql_ddl("CREATE INDEX IF NOT EXISTS ehr_ready ON ehr_patient_link_outbox(route_key,state,expires)")
    # Do not invent an end time for pre-existing revocations.
    frappe.db.sql_ddl("ALTER TABLE ehr_revoked ADD COLUMN IF NOT EXISTS effective_end BIGINT")


@dataclass
class Rows:
    data: tuple
    rowcount: int

    def __iter__(self):
        return iter(self.data)

    def fetchone(self):
        return self.data[0] if self.data else None

    def fetchall(self):
        return self.data


class SiteLedger:
    """Adapt the two existing SQLite ledgers' fixed queries, never caller-supplied SQL."""

    @contextmanager
    def transaction(self):
        from uuid import uuid4

        import frappe

        savepoint = "ehr_" + uuid4().hex
        frappe.db.savepoint(savepoint)
        try:
            yield self
        except Exception:
            frappe.db.rollback(save_point=savepoint)
            raise

    def execute(self, query, args=()):
        import frappe

        if query == "BEGIN IMMEDIATE":
            return  # The site entry point already holds the peer lock.
        sql = _NAME.sub(r"ehr_\1", query).replace("?", "%s")
        sql = sql.replace("INSERT OR IGNORE", "INSERT IGNORE")
        sql = sql.replace("ON CONFLICT(tenant,day) DO UPDATE SET", "ON DUPLICATE KEY UPDATE")
        if sql.lstrip().startswith("SELECT"):
            sql += " FOR UPDATE"
        data = frappe.db.sql(sql, tuple(args))
        return Rows(data, frappe.db._cursor.rowcount)

    def executemany(self, query, rows):
        for row in rows:
            self.execute(query, row)
