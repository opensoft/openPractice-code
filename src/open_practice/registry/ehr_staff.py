"""Request-scoped initial links for a provisioned registry. No public endpoint.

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


def _version(db, tokens, patient, snapshot, *, read_only=False):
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
    if rows and rows[0][1] == digest:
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
            "INSERT INTO ehr_registry_link_index(patient_key,link_id) VALUES(%s,%s)",
            (registry_binding_fingerprint(actor.practice_id, patient_id), sent["link_id"]),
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


def _run(action, request, *, route, peer, key):
    import frappe

    # A savepoint rollback may clear the Frappe write count even if earlier
    # writes are still live. Never commit or roll back the caller's connection.
    caller = frappe.local.db
    _clean(caller)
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


def preview(request, *, route, peer, key):
    return _run(PatientLinks.preview, request, route=route, peer=peer, key=key)


def confirm(request, *, route, peer, key):
    return _run(PatientLinks.confirm, request, route=route, peer=peer, key=key)


def reconcile(request, *, route, peer, key):
    """Read a stored result from the configured peer. Never accept a browser reply."""
    return _run(PatientLinks.reconcile, request, route=route, peer=peer, key=key)


def compare_recovered(request, *, route, peer, key):
    return _run(PatientLinks.compare_recovered, request, route=route, peer=peer, key=key)


def confirm_recovered(request, *, route, peer, key):
    return _run(PatientLinks.confirm_recovered, request, route=route, peer=peer, key=key)
