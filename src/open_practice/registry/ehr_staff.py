"""Request-scoped initial links for a provisioned registry. Only the staff API is exposed.

The trusted caller supplies a site route, an admitted peer and the private
journal key. Registry reads and audit use a dedicated connection. Neither
an approval nor a result enables billing or links a clinical encounter.
"""

from contextlib import contextmanager
from hashlib import sha256
from pathlib import Path
from uuid import uuid4

from open_practice.ehr_contract import EhrRefusal
from .ehr_link import LINK_CAPABILITY, PatientLinks
from .ehr_link_store import SiteLinkJournal
from .ehr_snapshot import registry_snapshot
from .fact_commands import practice_calendar_day
from .tokens import RegistryTokens, canonical_json
from .transport import ApiFault


_SCHEMA = Path(__file__).resolve().parents[1] / "ehr_contracts/openpractice-ehr-patient-link-1.0.schema.json"


def _version(db, tokens, patient, snapshot, *, read_only=False, advance=False):
    """Serialize observed projections under the registry practice and patient locks.

    The registry's optimistic revision is opaque. A dated contact or privacy
    change can affect the wire body even without a patient-role edit.
    """
    scope = [patient["practice_id"], patient["patient_id"]]
    key = sha256(canonical_json(scope)).hexdigest()
    digest = tokens.fingerprint("ehr_projection", [scope, snapshot])
    rows = db.sql(
        "SELECT ordinal, fingerprint FROM ehr_patient_projection WHERE patient_key=%s FOR UPDATE", (key,)
    )
    if rows and (type(rows[0][0]) is not int or rows[0][0] < 1):
        raise EhrRefusal("version_content_conflict")
    if rows and rows[0][1] == digest and not advance:
        return rows[0][0]
    if read_only:
        raise ApiFault(409, "refresh_search")
    if not rows:
        db.sql("INSERT INTO ehr_patient_projection(patient_key,ordinal,fingerprint) VALUES(%s,1,%s)", (key, digest))
        return 1
    version = rows[0][0] + 1
    db.sql("UPDATE ehr_patient_projection SET ordinal=%s,fingerprint=%s WHERE patient_key=%s", (version, digest, key))
    return version


def _clean(db):
    if db.transaction_writes:
        raise EhrRefusal()


class _StaffJournal(SiteLinkJournal):
    def approve(self, sent, actor, digest, ehr_issuer, binding):
        from open_practice.site import registry_binding_fingerprint

        super().approve(sent, actor, digest, ehr_issuer, binding)
        patient_id = sent["subject"]["openpractice_patient"]["value"]
        self.cursor.execute(
            "INSERT INTO ehr_registry_link_index(patient_key,link_id,calendar_route) VALUES(%s,%s,%s)",
            (registry_binding_fingerprint(actor.practice_id, patient_id), sent["link_id"], self.route_key()),
        )

    @contextmanager
    def transaction(self):
        import frappe

        try:
            with super().transaction():
                yield
        finally:
            # Keep the final read locks through journal commit, never delivery.
            frappe.db.rollback()


class _StaffLinks(PatientLinks):
    def __init__(self, route, peer, key):
        import frappe
        from . import audit, patients
        from .frappe_context import require_staff_session

        self.user = require_staff_session()
        self.db = frappe.db
        self.expected = self.observed = None
        super().__init__(
            route, session=require_staff_session, patient=patients.get_patient, peer=peer,
            journal=_StaffJournal(route, key=key), tokens=RegistryTokens(audit._master_key()), schema_path=_SCHEMA,
        )

    def _actor(self, required=LINK_CAPABILITY, *, locked=False):
        import frappe
        from .frappe_context import authorize_request
        from .recovery import require_serving

        require_serving()
        if required != LINK_CAPABILITY or self.session() != self.user:
            raise frappe.PermissionError()
        scope = dict(practice_id=self.route.practice_id, office_id=self.route.office_id, for_update=locked)
        reader = authorize_request(capability="patient.read", **scope)
        signer = authorize_request(capability=LINK_CAPABILITY, **scope)
        if self.db.get_value("User", self.user, "enabled", for_update=locked) != 1:
            raise frappe.PermissionError()
        if (reader.roster_id, reader.party_id) != (signer.roster_id, signer.party_id):
            raise frappe.PermissionError()
        if self.expected is None:
            self.expected = signer
        elif signer != self.expected:
            raise frappe.PermissionError()
        return signer

    def _admit(self, patient_id):
        # Resolve effective activity (including future lifecycle changes) before
        # disclosing the subject, and release the locks before calling the peer.
        self._locked_patient(patient_id)
        self.db.rollback()
        return super()._admit(patient_id)

    def _locked_patient(self, patient_id):
        import frappe
        from . import patients

        _clean(self.db)
        self.db.rollback()
        self._actor(locked=True)
        practice = self.route.practice_id
        try:
            patient = self.patient(practice, patient_id)
        except patients.PatientNotFound:
            raise frappe.PermissionError() from None
        if (patient["practice_id"] != practice or patient["office_id"] != self.route.office_id
                or patient["patient_id"] != patient_id or patient["active"] is not True):
            raise frappe.PermissionError()
        return patient

    def _locked(self, patient_id):
        patient = self._locked_patient(patient_id)
        return patient, registry_snapshot(patient, practice_calendar_day(self.route.practice_id))

    def _before_replay(self, approval):
        from . import audit

        self._locked_patient(approval["patient"])
        audit.record_event(self.expected, action="patient.ehr.link.reconcile", request_id=uuid4().hex,
                           subjects=[approval["patient"], approval["link_id"]])
        audit.commit_and_anchor(self.route.practice_id)

    def _verify_retry(self, actor, patient_id):
        # _locked_patient rechecks the original signer and both grants.
        self._locked_patient(patient_id)

    def _verify_recovery(self, actor, selection, chart, digest):
        # The staff comparison already rechecks the observed projection
        # under lock. Do not open another audit transaction before commit.
        self._verify_local(actor, selection["patient_id"])

    def _projection(self, selection):
        from . import audit

        patient_id = selection["patient_id"]
        patient, snapshot = self._locked(patient_id)
        version = _version(self.db, self.tokens, patient, snapshot)
        self.observed = (patient["revision"], version, snapshot)
        target = self.tokens.fingerprint("ehr_preview_target", [
            self.route.practice_id, self.route.ehr_issuer, selection["mode"], selection.get("ehr_patient_id"),
        ])
        audit.record_event(self.expected, action="patient.ehr.link.compare", request_id=uuid4().hex,
                           subjects=[patient_id, target])
        audit.commit_and_anchor(self.route.practice_id)
        return patient, version, snapshot

    def _verify_comparison(self, actor, patient_id):
        # Admission rechecks the expected signer both here and after remote I/O.
        self._admit(patient_id)
        self._verify_local(actor, patient_id)

    def _verify_local(self, actor, patient_id):
        patient, snapshot = self._locked(patient_id)
        version = _version(self.db, self.tokens, patient, snapshot, read_only=True)
        if actor != self.expected or self.observed != (patient["revision"], version, snapshot):
            raise ApiFault(409, "refresh_search")


def _site_key():
    import frappe

    try:
        key = bytes.fromhex(frappe.conf.get("registry_ehr_journal_key"))
    except (ValueError, TypeError):
        raise EhrRefusal() from None
    if len(key) != 32:
        raise EhrRefusal()
    return key


def _require_key(key):
    import hmac

    if not isinstance(key, bytes) or not hmac.compare_digest(_site_key(), key):
        raise EhrRefusal()


def _run(action, request, *, route, peer, key):
    import frappe

    # A savepoint rollback may clear the Frappe write count even if earlier
    # writes are still live. Never commit or roll back the caller's connection.
    caller = frappe.local.db
    _clean(caller)
    _require_key(key)
    try:
        frappe.connect(set_admin_as_user=False)
        if frappe.local.db is caller:
            raise EhrRefusal()
        return action(_StaffLinks(route, peer, key), request)
    finally:
        owned = frappe.local.db
        frappe.local.db = caller
        if owned is not caller:
            owned.close()


def _bound_patient(route, uid):
    from . import patients

    patient = patients.get_patient(route.practice_id, uid)
    if patient["office_id"] != route.office_id or patient["patient_id"] != uid:
        raise EhrRefusal("unauthorized")
    return patient


def current_projection(row, route, *, read_only=False):
    import frappe
    from . import audit

    patient = _bound_patient(route, row["patient"])
    try:
        snapshot = registry_snapshot(patient, practice_calendar_day(route.practice_id))
    except EhrRefusal:
        if read_only:
            # Conflicting contact routes need local repair before a new review.
            raise ApiFault(409, "action_held") from None
        raise
    version = _version(frappe.db, RegistryTokens(audit._master_key()), patient, snapshot, read_only=read_only)
    return snapshot, version


@contextmanager
def review_transaction(journal, patient_id):
    import frappe

    with registry_transaction(journal.route, patient_id, journal.owner) as (binding, _):
        with journal.enlisted(frappe.db._cursor):
            yield binding


@contextmanager
def registry_transaction(route, patient_id, owner):
    """Use an independent connection. Lock the practice before the channel, as registry edits do."""
    import frappe
    from open_practice.site import registry_binding_fingerprint
    from .recovery import require_serving

    caller = frappe.local.db
    _clean(caller)
    try:
        frappe.connect(set_admin_as_user=False)
        db = frappe.local.db
        if db is caller:
            raise EhrRefusal()
        require_serving()
        if not db.get_value("Registry Practice", {"name": route.practice_id, "active": 1}, "name", for_update=True):
            raise EhrRefusal("unauthorized")
        patient = _bound_patient(route, patient_id)
        binding = registry_binding_fingerprint(route.practice_id, patient_id)
        if not db.get_value("Registry Roster Binding", {
                "name": owner, "practice": route.practice_id, "active": 1, "actor_kind": "human",
        }, "name", for_update=True):
            raise EhrRefusal("unauthorized")
        yield binding, patient
        db.commit()
    finally:
        owned = frappe.local.db
        frappe.local.db = caller
        if owned is not caller:
            owned.close()


def review_actor(patient):
    import frappe
    from .ehr_review import REVIEW_CAPABILITY
    from .frappe_context import authorize_request

    scope = dict(practice_id=patient["practice_id"], office_id=patient["office_id"], for_update=True)
    reviewer = authorize_request(capability=REVIEW_CAPABILITY, **scope)
    for capability in ("patient.read", "patient.update"):
        actor = authorize_request(capability=capability, **scope)
        if (actor.roster_id, actor.party_id) != (reviewer.roster_id, reviewer.party_id):
            raise frappe.PermissionError()
    return reviewer


def verify_reassertion(patient, actor, request):
    """Only recover the original decision while that link is still active."""
    from .ehr_resumption import REASSERT

    linked = indexed_links(patient, link_id=request["link_id"])
    if linked:
        for row in linked[1]:
            decision = row.get("last_decision") or {}
            if (row["link_id"] == request["link_id"] and row["state"] == "active"
                    and decision.get("review_id") == request["review_id"]
                    and decision.get("actor") == actor.roster_id and decision.get("reason") == REASSERT):
                return
    raise ApiFault(409, "stale_revision")


def reassert(patient, actor, request):
    """The user can identify the alert and version, never supply a replacement value."""
    import frappe
    from .ehr_resumption import REASSERT

    linked = _publication_links(indexed_links(patient))
    if not linked:
        raise ApiFault(409, "stale_revision")
    journal, rows = linked
    row = next((r for r in rows if r["link_id"] == request["link_id"] and r.get("rejection")
                and r["review_id"] == request["review_id"]), None)
    if not row:
        raise ApiFault(409, "stale_revision")
    snapshot, version = current_projection(row, journal.route, read_only=True)
    expected = request["demographic_version"]
    if type(expected) is not int or version != expected:
        raise ApiFault(409, "stale_revision")
    with journal.enlisted(frappe.db._cursor):
        journal.reopen(row, snapshot, version, actor, REASSERT)
    if review_actor(patient) != actor:
        raise frappe.PermissionError()


def indexed_links(patient, *, link_id=None):
    """Select authenticated links indexed to this patient, under the caller's registry lock."""
    import frappe
    from open_practice.ehr_transport import config
    from open_practice.site import registry_binding_fingerprint
    from .ehr_link import LinkRoute
    from .ehr_hold_store import ReviewJournal

    if not frappe.conf.get("ehr_exchange") and not frappe.db.sql(
        "SELECT 1 FROM information_schema.tables WHERE table_schema=DATABASE() AND table_name='ehr_registry_link_index'"
    ):
        return None
    binding = registry_binding_fingerprint(patient["practice_id"], patient["patient_id"])
    if link_id is None:
        ids = frappe.db.sql(
            "SELECT link_id FROM ehr_registry_link_index WHERE patient_key=%s ORDER BY link_id FOR UPDATE", (binding,))
    else:
        ids = frappe.db.sql(
            "SELECT link_id FROM ehr_registry_link_index WHERE patient_key=%s AND link_id=%s FOR UPDATE",
            (binding, link_id))
    if not ids:
        return None
    cfg = config("practice")
    route = LinkRoute(patient["practice_id"], patient["office_id"], cfg["practice"], cfg["chart"])
    journal = ReviewJournal(route, key=_site_key())
    with journal.enlisted(frappe.db._cursor):
        selected = []
        for uid, in ids:
            row = journal.entry(uid)
            if not row or row["patient"] != patient["patient_id"]:
                raise EhrRefusal()
            selected.append(row)
    return journal, selected


def _publication_links(links):
    if not links:
        return None
    journal, rows = links
    return journal, [row for row in rows if row["state"] in ("active", "identity_review")]


def _restore_fields(journal, row, patient, snapshot):
    """Upgrade early link evidence only when the original projection can be proven."""
    import frappe
    from . import audit

    if "field_keys" in row or snapshot is None:
        return
    try:
        version = _version(frappe.db, RegistryTokens(audit._master_key()), patient, snapshot, read_only=True)
    except ApiFault as exc:
        if exc.code != "refresh_search":
            raise
        return
    if row["version"] == version:
        row["field_keys"] = journal._field_keys(snapshot)
        journal.cursor.execute("UPDATE ehr_patient_link SET evidence=%s WHERE pair=%s AND link_id=%s",
                               (journal._seal(row), journal.pair, row["link_id"]))


def _block(journal, uid, version, owner, cause):
    cursor = journal.cursor
    cursor.execute("UPDATE ehr_patient_link_outbox SET state='withheld',lease=NULL,expires=NULL "
                   "WHERE link_id=%s AND state IN ('pending','sending','work')", (uid,))
    cursor.execute("SELECT 1 FROM ehr_patient_link_outbox "
                   "WHERE link_id=%s AND ordinal=%s AND state='blocked' AND cause=%s FOR UPDATE",
                   (uid, version, cause))
    if not cursor.fetchone():
        _resolve_block(journal, uid)
        cursor.execute("INSERT INTO ehr_patient_link_outbox(message_id,link_id,ordinal,sealed,route_key,state,owner,cause) "
                       "VALUES(%s,%s,%s,'',%s,'blocked',%s,%s)",
                       (str(uuid4()), uid, version, journal.route_key(), owner, cause))
    return "blocked"


def _resolve_block(journal, uid):
    journal.cursor.execute("UPDATE ehr_patient_link_outbox SET state='resolved' "
                           "WHERE link_id=%s AND state='blocked'", (uid,))


def _publish(journal, row, after, version, owner, patient_reported, *, integration=None, request_id=None):
    """Persist a validated snapshot, or block stale delivery on an unrepresentable edit."""
    from open_practice.ehr_contract import load_validator
    from .ehr_link import DIGEST, _validate
    from .ehr_publication import UPDATED, demographic_message

    validator = load_validator(_SCHEMA, DIGEST)
    # A dated change can precede a staff edit before the scheduled pass.
    # Never guess which fields changed if history cannot be authenticated.
    try:
        changed = journal.changed_fields(journal.previous_fields(row), after, validator) if after is not None else []
    except EhrRefusal:
        return _block(journal, row["link_id"], version, owner, "baseline")
    reason = "patient_reported_change" if patient_reported else None
    message = demographic_message(journal.references(row), after, version, changed, integration or owner,
                                  source="integration" if integration else "staff",
                                  reason="status_change" if integration else reason, request_id=request_id)
    try:
        _validate(validator, message, UPDATED)
    except EhrRefusal:
        return _block(journal, row["link_id"], version, owner, "")
    _resolve_block(journal, row["link_id"])
    journal.enqueue(message)
    return "queued"


@contextmanager
def publishing(patient, actor, *, privacy_party=None, patient_reported=False, correction=None):
    """Wrap an authorized registry command. No peer I/O and no new transaction."""
    import frappe
    from . import patients, same_person

    practice = patient["practice_id"]
    if actor.practice_id != practice:
        raise frappe.PermissionError()
    affected = {patient["patient_id"]: patient}
    if privacy_party is not None:
        parties = same_person.protected_members(practice, privacy_party) | {privacy_party}
        for uid in patients.roles_for_parties(practice, parties):
            if uid not in affected:
                affected[uid] = patients.get_patient(practice, uid)
    with _publishing(actor, affected, patient_reported, correction=correction):
        yield


@contextmanager
def publishing_group(actor, parties, *, conflict_tokens=None):
    """Capture changes to inherited flags, never the other party's alternate destinations."""
    from . import patients, same_person

    practice = actor.practice_id
    group = set()
    for party in parties:
        group.update(same_person.protected_members(practice, party))
    roles = patients.roles_for_parties(practice, group)
    affected = {uid: patients.get_patient(practice, uid) for uid in roles}
    with _publishing(actor, affected, False, conflict_tokens=conflict_tokens) as targets:
        yield targets


@contextmanager
def _publishing(actor, affected, patient_reported, *, correction=None, conflict_tokens=None):
    from . import effects, patients
    from .ehr_publication import _project

    work = []
    day = None
    targets = {}
    for uid, current in affected.items():
        indexed = indexed_links(current)
        if conflict_tokens is not None:
            targets[uid] = effects.conflict_target(actor.practice_id, indexed, conflict_tokens)
        links = _publication_links(indexed)
        if links and links[1]:
            day = day or practice_calendar_day(actor.practice_id)
            before = _project(current, day)
            journal, rows = links
            if any("field_keys" not in row for row in rows):
                import frappe

                with journal.enlisted(frappe.db._cursor):
                    for row in rows:
                        _restore_fields(journal, row, current, before)
            work.append((uid, journal, rows, before))
    if correction and not any(row["link_id"] == correction["link_id"] and row["state"] == "active"
                              for _, _, rows, _ in work for row in rows):
        raise ApiFault(409, "stale_revision")
    yield targets
    for uid, journal, rows, before in work:
        current = patients.get_patient(actor.practice_id, uid)
        after = _project(current, day)
        if correction and (before == after or after is None):
            raise ApiFault(409, "stale_revision")
        if before != after or before is None:
            corrected = current["birth_date"] != affected[uid]["birth_date"]
            _publish_change(current, journal, rows, before, after, actor, patient_reported, corrected,
                            correction=correction)


def _publish_change(current, journal, rows, before, after, actor, patient_reported, corrected, *, correction=None):
    import frappe
    from . import audit

    # A dated fact may have taken effect since the last observation. A real
    # edit reverting that change still needs a fresh ordinal.
    version = _version(frappe.db, RegistryTokens(audit._master_key()), current, after, advance=before != after)
    with journal.enlisted(frappe.db._cursor):
        for row in rows:
            if version <= row.get("recheck", {}).get("version", row["version"]):
                raise EhrRefusal("version_content_conflict")
            if row["state"] != "active":
                if corrected and row.get("rejection"):
                    journal.reopen(row, after, version, actor, "staff_correction")
                continue
            if before is None and after is None and _already_blocked(journal, row, version):
                continue
            request_id = correction["request_id"] if correction and row["link_id"] == correction["link_id"] else None
            result = _publish(journal, row, after, version, actor.roster_id, patient_reported, request_id=request_id)
            if request_id and result != "queued":
                raise ApiFault(409, "stale_revision")


def _already_blocked(journal, row, version):
    journal.cursor.execute("SELECT state FROM ehr_patient_link_outbox WHERE link_id=%s AND ordinal=%s FOR UPDATE",
                           (row["link_id"], version))
    prior = journal.cursor.fetchone()
    return prior and prior[0] == "blocked"


def publication_alerts(patient):
    """Read only coded outcomes for the already authorized and locked patient."""
    import frappe
    from open_practice.site import registry_binding_fingerprint

    if not frappe.conf.get("ehr_exchange") or not frappe.conf.get("registry_ehr_journal_key"):
        return []
    from open_practice.ehr_transport import config
    from .ehr_link import LinkRoute

    binding = registry_binding_fingerprint(patient["practice_id"], patient["patient_id"])
    cfg = config("practice")
    issuer = cfg["chart"]
    route = LinkRoute(patient["practice_id"], patient["office_id"], cfg["practice"], issuer)
    journal = SiteLinkJournal(route, key=_site_key())
    alerts = list(frappe.db.sql(
        "SELECT DISTINCT %s AS ehr_issuer, o.ordinal AS version, o.owner, "
        "CASE WHEN a.result='rejected' THEN a.result ELSE o.state END AS result, "
        "CASE WHEN o.cause='baseline' THEN 'baseline_unavailable' ELSE a.reason END AS reason "
        "FROM ehr_registry_link_index i JOIN ehr_patient_link_outbox o ON i.link_id=o.link_id "
        "JOIN ehr_patient_link l ON l.link_id=o.link_id "
        "LEFT JOIN ehr_patient_update_receipt a ON o.message_id=a.original "
        "LEFT JOIN ehr_revoked r ON r.pair=%s AND r.uid=l.link_id "
        "WHERE i.patient_key=%s AND o.route_key=%s AND l.pair=%s AND r.uid IS NULL "
        "AND (o.state IN ('work','blocked') OR a.result='rejected') ORDER BY version",
        (issuer, journal.channel, binding, journal.route_key(), journal.pair), as_dict=True))
    # Avoid serializing ordinary reads on the issuer-pair writer lock.
    holds = frappe.db.sql(
        "SELECT l.link_id,l.evidence FROM ehr_registry_link_index i JOIN ehr_patient_link l ON l.link_id=i.link_id "
        "LEFT JOIN ehr_revoked r ON r.pair=%s AND r.uid=l.link_id "
        "WHERE i.patient_key=%s AND l.pair=%s AND l.state='identity_review' AND r.uid IS NULL",
        (journal.channel, binding, journal.pair))
    for uid, evidence in holds:
        row = journal._decode(evidence)
        if not row.get("delivery_hold"):
            continue
        from dataclasses import asdict
        if (row["patient"] != patient["patient_id"] or row["link_id"] != uid or row["route"] != asdict(route)
                or row["channel"] != journal.channel or row["site"] != journal.site or row["state"] != "identity_review"):
            raise EhrRefusal()
        from . import audit
        from .ehr_publication import _project
        day = practice_calendar_day(route.practice_id)
        current = _bound_patient(route, patient["patient_id"])
        version = _version(frappe.db, RegistryTokens(audit._master_key()), current, _project(current, day))
        if rejected := row.get("rejection"):
            alerts.append(dict(ehr_issuer=issuer, version=version, link_id=uid, review_id=row["review_id"],
                               owner=rejected["owner"], result="hold_rejected", reason="date_of_birth_not_confirmed"))
        else:
            alerts.append(dict(ehr_issuer=issuer, version=version, owner=None, result="identity_review",
                               reason=row["reason"]))
    return alerts


def preview(request, *, route, peer, key):
    return _run(PatientLinks.preview, request, route=route, peer=peer, key=key)


def confirm(request, *, route, peer, key):
    return _run(PatientLinks.confirm, request, route=route, peer=peer, key=key)


def reconcile(request, *, route, peer, key):
    """Read a stored result from the configured peer. Never accept a browser reply."""
    return _run(PatientLinks.reconcile, request, route=route, peer=peer, key=key)


def compare_pending(request, *, route, peer, key):
    return _run(PatientLinks.compare_pending, request, route=route, peer=peer, key=key)


def compare_recovered(request, *, route, peer, key):
    return _run(PatientLinks.compare_recovered, request, route=route, peer=peer, key=key)


def confirm_recovered(request, *, route, peer, key):
    return _run(PatientLinks.confirm_recovered, request, route=route, peer=peer, key=key)
