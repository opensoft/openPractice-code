"""EB-09 adapters for the trusted integration, Frappe staff API and scheduler."""

from time import time

from open_practice.ehr_contract import EhrRefusal, call_peer, require_uuid
from open_practice.ehr_transport import config
from . import ehr_staff
from .context import RegistryAccessDenied
from .ehr_correction_store import CorrectionJournal
from .ehr_corrections import CorrectionRoute, Corrections
from .ehr_delivery import _Channel
from .ehr_link import LinkRoute
from .ehr_link_store import _check
from .ehr_review import LinkReviews, REVIEW_CAPABILITY
from .tokens import RegistryTokens
from .transport import ApiFault


def _now():
    return int(time())


def _route(practice, office):
    cfg = config("practice")
    return LinkRoute(practice, office, cfg["practice"], cfg["chart"])


def _policy(route):
    import frappe

    settings = frappe.conf.get("registry_ehr_corrections", {}).get(route.practice_id, {}).get(route.office_id)
    _check(isinstance(settings, dict))
    return CorrectionRoute(**settings)


class _Publisher:
    """Adapt the existing patient command and publication transaction to Corrections."""

    def __init__(self, route, assignment, *, peer=None, patient=None, edit=None):
        key = ehr_staff._site_key()
        self.store = CorrectionJournal(route, key, assignment.owner)
        self.links = _Channel(route, session=None, patient=None, peer=peer, journal=self.store,
                              tokens=RegistryTokens(key), schema_path=ehr_staff._SCHEMA)
        self.reviews = LinkReviews(self.links)
        self.patient = patient
        self.edit = edit

    def _read(self, patient_id, actor):
        from open_practice.site import registry_binding_fingerprint

        _check(self.patient["patient_id"] == patient_id and actor.practice_id == self.links.route.practice_id)
        # Read the last ordinal without projecting contact destinations. A
        # privacy block must not prevent local comparison or coded decline.
        binding = registry_binding_fingerprint(actor.practice_id, patient_id)
        self.store.cursor.execute("SELECT ordinal FROM ehr_patient_projection WHERE patient_key=%s FOR UPDATE",
                                  (binding,))
        row = self.store.cursor.fetchone()
        _check(row and type(row[0]) is int and row[0] > 0)
        return self.patient, row[0]

    def _edit_locked(self, patient_id, capability, write, actor, *, correction):
        _check(capability == "patient.update" and patient_id == self.patient["patient_id"])
        return self.edit(self.patient, actor, write, correction)


def _affected(patient):
    from . import lifecycle

    return lifecycle.affected_parties(patient, ehr_staff.practice_calendar_day(patient["practice_id"]))


def _lock_recipients(route, bindings):
    """Lock cross-practice users in a stable order before the common issuer pair."""
    import frappe

    users = {}
    for binding in sorted(bindings):
        user = frappe.db.get_value("Registry Roster Binding",
                                   {"practice": route.practice_id, "name": binding}, "user", for_update=True)
        if user:
            users[binding] = user
    enabled = {user for user in sorted(set(users.values()))
               if frappe.db.get_value("User", user, "enabled", for_update=True) == 1}
    return {binding: user for binding, user in users.items() if user in enabled}


def _require_recipients(route, patient_id, recipients, users):
    from .frappe_context import resolve_staff_actor

    affected = _affected(ehr_staff._bound_patient(route, patient_id))
    for binding in set(recipients):
        user = users.get(binding)
        _check(user)
        for capability in ("patient.read", "patient.update", REVIEW_CAPABILITY):
            actor = resolve_staff_actor(user, practice_id=route.practice_id, office_id=route.office_id,
                                        capability=capability, for_update=True)
            _check(actor.roster_id == binding and actor.party_id not in affected)


class _Intake(Corrections):
    def __init__(self, publisher, *, route, users):
        super().__init__(publisher, route=route, now=_now)
        self.users = users

    def _validate_assignment(self, row):
        _require_recipients(self.links.route, row["patient"],
                            (self.route.owner, self.route.cover, self.route.controller), self.users)


class _StaffCorrections(Corrections):
    def _require_independent(self, actor, patient):
        if actor.party_id in _affected(patient):
            raise RegistryAccessDenied("Registry access denied.")

    def _staff(self):
        return ehr_staff.review_actor(self.publisher.patient)

    def _assigned(self, item, actor):
        return actor.roster_id == item["owner"] or actor.roster_id in item["raised"]

    def replay(self, actor, decision):
        """The receipt binds the original command. Release only its still-authorized outcome."""
        item = self.journal.correction(decision["work_id"])
        if not item or item["state"] != decision["outcome"] or item.get("decider") != actor.roster_id:
            raise ApiFault(409, "stale_revision")
        row = self.publisher.reviews._row(item["link_id"])
        if row["state"] != "active" or row["patient"] != decision["patient_id"]:
            raise ApiFault(409, "stale_revision")
        self._require_independent(actor, self.publisher.patient)
        if not self._assigned(item, actor):
            raise RegistryAccessDenied("Registry access denied.")
        return {"outcome": item["state"]}

    def _basis(self, actor, row, item, patient, version):
        # Even if demographics stayed unchanged, a new link decision
        # invalidates any comparison made before that review.
        saved = item if "last_decision" in item else self.journal._read(row["link_id"])
        return super()._basis(actor, row, item, patient, version) + [saved.get("last_decision")]


def receive(message, *, access, route, peer):
    """Integration-only entry. Verify current peer access before taking local locks."""
    policy = _policy(route)
    publisher = _Publisher(route, policy, peer=peer)
    publisher.links._admit_channel(access)
    _check(isinstance(message, dict) and call_peer(peer.access, access.subject) == access)
    journal = publisher.store
    import frappe

    require_uuid(message.get("link_id"))
    with ehr_staff.registry_transaction(route, access.subject, journal.owner) as (binding, _):
        users = _lock_recipients(route, {policy.owner, policy.cover, policy.controller})
        with journal.enlisted(frappe.db._cursor):
            journal.cursor.execute(
                "SELECT 1 FROM ehr_registry_link_index WHERE link_id=%s AND patient_key=%s FOR UPDATE",
                (message["link_id"], binding))
            _check(journal.cursor.fetchone())
            return _Intake(publisher, route=policy, users=users).receive(message, access=access)


def staff_work(patient, actor, *, decision=None, edit=None, replay=False):
    """Called under the staff API's practice lock. Only that API commits and anchors."""
    import frappe

    route = _route(patient["practice_id"], patient["office_id"])
    policy = _policy(route)
    publisher = _Publisher(route, policy, patient=patient, edit=edit)
    if decision is None:
        from open_practice.site import registry_binding_fingerprint

        binding = registry_binding_fingerprint(route.practice_id, patient["patient_id"])
        if not frappe.db.sql(
                "SELECT 1 FROM ehr_registry_link_index i JOIN ehr_patient_correction c ON c.link_id=i.link_id "
                "WHERE i.patient_key=%s AND c.state='pending' LIMIT 1", (binding,)):
            return []
    service = _StaffCorrections(publisher, route=policy, now=_now)
    try:
        with publisher.store.enlisted(frappe.db._cursor):
            if service._staff() != actor:
                raise frappe.PermissionError()
            if decision is None:
                results = service.work(patient["patient_id"])
                if any(item.get("can_apply") for item in results):
                    from .ehr_publication import _project

                    if _project(patient, ehr_staff.practice_calendar_day(route.practice_id)) is None:
                        for item in results:
                            if "can_apply" in item:
                                item["can_apply"] = False
                return results
            if replay:
                return service.replay(actor, decision)
            return service.decide(decision)
    except RegistryAccessDenied:
        if decision is None:
            return []
        raise ApiFault(403, "permission_denied") from None


def _escalate_office(route):
    import frappe

    policy = _policy(route)
    publisher = _Publisher(route, policy)
    blocked = False

    def eligible(item):
        nonlocal blocked
        patient = publisher.store.entry(item["link_id"])["patient"]
        try:
            _require_recipients(route, patient, (item["cover"], item["controller"]), users)
        except (RegistryAccessDenied, EhrRefusal):
            publisher.store.defer(item["work_id"], _now())
            blocked = True
            return False
        return True

    _check(frappe.db.get_value("Registry Practice", route.practice_id, "active", for_update=True) == 1)
    now = _now()
    # Only the locked second pass acts on work. The practice lock keeps
    # assignment changes out while we collect and lock the user rows.
    bindings = set()
    for saved in publisher.store.candidates(frappe.db._cursor, now):
        item = publisher.store._decode(saved[-1])
        if item["state"] == "pending":
            bindings.update((item["cover"], item["controller"]))
    users = _lock_recipients(route, bindings)
    with publisher.store.enlisted(frappe.db._cursor):
        count = Corrections(publisher, route=policy, now=lambda: now).escalate(eligible=eligible)
    return count, blocked


def escalate_due():
    """Advance saved assignments, even during review. No staff request or peer call."""
    import frappe
    from .recovery import require_serving

    offices = frappe.conf.get("registry_ehr_corrections")
    if not offices:
        return 0
    ehr_staff._clean(frappe.db)
    require_serving()
    total = 0
    failed = False
    for practice, locations in offices.items():
        for office in locations:
            try:
                count, blocked = _escalate_office(_route(practice, office))
                frappe.db.commit()
                total += count
                failed |= blocked
            except Exception:
                frappe.db.rollback()
                failed = True
    if failed:
        raise RuntimeError("Scheduled correction review failed. Pending items will retry.")
    return total
