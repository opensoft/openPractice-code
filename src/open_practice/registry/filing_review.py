"""EB-17/18. Isolated identity-review escape using the draft Thread 1.0 contract.

Only the synthetic journal implements this port. The journal locks the visit,
link, work, alerts and both frozen records together. No HTTP route or sender.
"""

from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

from cryptography.fernet import InvalidToken

from open_practice import billing, manual_charge, test_subscriber_roster as rehearsal
from open_practice.ehr_contract import load_validator
from open_practice.frozen_837p import freeze_837p, load_frozen_json, render_frozen_837p
from .context import RegistryAccessDenied
from .patients import parse_identity
from .tokens import canonical_json
from .transport import ApiFault, closed_fields, opaque_id


THREAD_DIGEST = "14e29232ff7899b689a3a20e0fe16d5f8e9c53650f42ccbaed4b42d65c67fec8"
ATTEST = "billing.identity.attest"
ENTER = "billing.manual.enter"
CANCEL = "billing.batch.cancel"
EVIDENCE = "billing.evidence.read"
BASES = ("photo_id", "two_identifiers")
ZONE = ZoneInfo("America/Denver")


@dataclass(frozen=True)
class FilingVisit:
    """Trusted synthetic booking and roster assignment. Never copied from the command."""

    thread: str
    practice: str
    office: str
    patient: str
    link: str
    review: str
    visit: str
    subscriber: str
    service_day: str
    case: str
    hold: str
    owner: str
    cover: str
    manager: str
    deadline: str
    cancel_minutes: int
    threshold_days: int = 14

    def clocks(self):
        if (type(self.threshold_days) is not int or self.threshold_days <= 0
                or type(self.cancel_minutes) is not int or self.cancel_minutes <= 0):
            raise ValueError("Missing filing policy.")
        deadline = datetime.fromisoformat(self.deadline)
        if (deadline.utcoffset() is None
                or deadline.astimezone(ZONE).isoformat() != self.deadline):
            raise ValueError("The filing deadline must use the practice offset.")
        # Civil filing days can span a daylight-saving change. A cancellation delay
        # is elapsed time, always measured on the UTC clock.
        threshold = deadline.astimezone(ZONE) - timedelta(days=self.threshold_days)
        return threshold.astimezone(timezone.utc), deadline.astimezone(timezone.utc)


def _check_thread(validator, visit, snapshot):
    if (not validator.is_valid(snapshot) or snapshot.get("record_kind") != "thread"
            or snapshot["contract_version"] != "1.0" or snapshot["minted_under"] != "1.0"
            or snapshot["thread_id"] != visit.thread or snapshot["thread_type"] != "visit"
            or snapshot["owner_ref"] != visit.owner
            or snapshot["station"] != "seen" or snapshot["condition"] != "held"):
        raise ApiFault(409, "action_held")
    holds = snapshot["holds"]
    by_id = {item["hold_id"]: item for item in holds}
    identity = by_id.get(visit.hold)
    if (len(by_id) != len(holds) or not identity or identity["reason"] != "identity_review"
            or identity["owner_ref"] != visit.owner
            or identity.get("clock") != {"kind": "filing_deadline", "due_at": visit.deadline}
            or identity["release"] != {"link_id": visit.link, "review_id": visit.review, "visit_ref": visit.visit}):
        raise ApiFault(409, "action_held")
    # This escape disposes of exactly one identity hold. Every other gate keeps
    # its own authority. Do not copy arbitrary release parameters into work.
    return len(holds) > 1


def _entry(visit, payload, actor, now):
    closed_fields(payload, {"diagnoses", "lines", "place_of_service", "coverage_verified"})
    if (payload["coverage_verified"] is not True or payload["place_of_service"] not in ("01", "60", "11")
            or not isinstance(payload["lines"], list) or not payload["lines"]):
        raise ApiFault(400, "invalid_request")
    for line in payload["lines"]:
        closed_fields(line, {"procedure_code", "charge", "units", "diagnosis_pointers"}, {"modifiers"})
        if not all(isinstance(value, str) for value in line.values()):
            raise ApiFault(400, "invalid_request")
    return {
        "name": visit.case, "charge_source": "Manual", "manual_visit_ref": visit.visit,
        "subscriber_ref": visit.subscriber, "service_date": visit.service_day,
        "manual_reason": manual_charge.IDENTITY_REVIEW, "manual_final": 1,
        "manual_actor": actor.roster_id, "manual_at": now.isoformat(),
        "manual_diagnoses": ", ".join(manual_charge.diagnoses(payload["diagnoses"])),
        "coverage_verified": 1, "charges": payload["lines"], "place_of_service": payload["place_of_service"],
    }


def _roster(work):
    # The encrypted journal predates roster versions. Only those first entries
    # omit the edition. A live patient edit must never select a different one.
    if work is None:
        return rehearsal.CURRENT
    try:
        return rehearsal.RehearsalRoster(work.get("rehearsal_roster", "original"))
    except ValueError:
        raise ApiFault(409, "action_held") from None


def _claim(case, attestation, now, work):
    digest = sha256(canonical_json(attestation)).hexdigest()
    entry = manual_charge._capture(case, review_digest=digest)
    claim = billing._claim_from_facts(
        case, entry, today=now.astimezone(ZONE).date(), roster=_roster(work), registry_identity=None,
    )
    return entry, claim


class FilingReview:
    """Trusted scheduler plus named staff operations. Only a test batch can be frozen."""

    def __init__(self, links, *, thread_schema, now, settings):
        self.links = links
        self.store = links.journal
        self.tokens = links.tokens
        self.schema = thread_schema
        self.now = now
        self.settings = settings

    def _time(self):
        now = self.now()
        if now.utcoffset() is None:
            raise ValueError("A server clock with an offset is required.")
        return now.astimezone(timezone.utc)

    def _seal(self, purpose, key, value):
        return self.tokens.cipher.encrypt(canonical_json([purpose, key, value]))

    def _open(self, purpose, key, value):
        try:
            tag, ref, body = load_frozen_json(self.tokens.cipher.decrypt(value))
        except (InvalidToken, ValueError, TypeError):
            raise ApiFault(409, "action_held") from None
        if (tag, ref) != (purpose, key):
            raise ApiFault(409, "action_held")
        return body

    def _binding(self, visit):
        return self.tokens.fingerprint("filing_visit", asdict(visit))

    def _staff(self, visit, capability):
        actor = self.links._actor(capability)
        if (actor.practice_id != visit.practice or actor.office_id != visit.office
                or actor.roster_id not in (visit.owner, visit.cover, visit.manager)
                or not self.store.active_member(visit.practice, visit.office, actor.roster_id)):
            raise RegistryAccessDenied()
        self._patient(visit)
        return actor

    def _patient(self, visit):
        patient, _ = self.links.patient(visit.practice, visit.patient)
        if (patient["patient_id"] != visit.patient or patient["practice_id"] != visit.practice
                or patient["office_id"] != visit.office or patient["active"] is not True):
            raise RegistryAccessDenied()
        return patient

    def _match_subscriber(self, visit, work):
        patient = self._patient(visit)
        try:
            identity = parse_identity(patient["legal_name"], patient["birth_date"])
            billing._payer_sex(_roster(work).get_subscriber(visit.subscriber), {
                "legal_name_key": identity["match_key"], "birth_date": identity["birth_date"],
                "administrative_sex": patient["administrative_sex"],
            })
        except (ValueError, KeyError, TypeError):
            raise ApiFault(409, "action_held") from None

    def _visit(self, key):
        visit = self.store.filing_visit(opaque_id(key))
        route = self.links.route
        if (not visit or visit.thread != key
                or (visit.practice, visit.office) != (route.practice_id, route.office_id)):
            raise RegistryAccessDenied()
        return visit

    def _current(self, visit, work):
        row = self.store.entry(visit.link)
        route = self.links.route
        if (not row or row["state"] != "identity_review" or row["review_id"] != visit.review
                or row["patient"] != visit.patient or row["office_id"] != visit.office
                or row["practice_id"] != visit.practice or row["practice_issuer"] != route.practice_issuer
                or row["ehr_issuer"] != route.ehr_issuer):
            raise ApiFault(409, "action_held")
        self._match_subscriber(visit, work)
        for ref in (visit.owner, visit.cover, visit.manager):
            if not self.store.active_member(visit.practice, visit.office, ref):
                raise RegistryAccessDenied()
        validator = load_validator(self.schema, THREAD_DIGEST)
        return _check_thread(validator, visit, self.store.filing_thread(visit.thread))

    def _work_scope(self, visit):
        # A closed record belongs to this visit even if staff or policy later change.
        return self.tokens.fingerprint("filing_work", [
            visit.practice, visit.office, visit.thread, visit.patient, visit.visit, visit.case,
        ])

    def _work(self, visit):
        data = self.store.work(visit.thread)
        # Authenticated ciphertext alone does not distinguish an old queued copy
        # from the current, cancelled decision. Check the append-only journal.
        if data != self.store.latest_work(visit.thread):
            raise ApiFault(409, "action_held")
        if data is None:
            return None
        work = self._open("work", self._work_scope(visit), data)
        if work["state"] not in ("released", "cancelled") and work["binding"] != self._binding(visit):
            raise ApiFault(409, "action_held")
        return work

    def _write(self, visit, work, now, event, *, actor=None, raise_work=False):
        key = visit.thread
        work["updated"] = now.isoformat()
        work["binding"] = self._binding(visit)
        self.store.save_work(key, self._seal("work", self._work_scope(visit), work))
        self.store.event(key, event, actor.roster_id if actor else "filing_clock", now.isoformat())
        if event in ("threshold_reached", "cancel_window", "cancelled", "released") or raise_work:
            recipients = {visit.owner}
            if raise_work:
                recipients.update((visit.cover, visit.manager))
            for recipient in sorted(recipients):
                self.store.alert(key, recipient, event, now.isoformat(), work.get("cancel_until"))

    def _view(self, visit, work, now):
        threshold, deadline = visit.clocks()
        result = {"state": work["state"] if work else "waiting", "owner": visit.owner,
                  "threshold": threshold.isoformat(), "deadline": deadline.isoformat()}
        if work and work["state"] == "queued":
            end = datetime.fromisoformat(work["cancel_until"])
            result.update(tier=3, cancel_until=work["cancel_until"], can_cancel=now < end)
        if work and work["state"] == "attested":
            result["attestation_id"] = work["attestation"]["id"]
        return result

    def status(self, key):
        with self.store.transaction():
            visit = self._visit(key)
            self._staff(visit, CANCEL)
            return self._view(visit, self._work(visit), self._time())

    def inbox(self):
        """Read actionable notices from the same transaction that recorded the decision."""
        with self.store.transaction():
            actor = self.links._actor(CANCEL)
            now = self._time()
            items = []
            for key, event in self.store.notices_for(actor.practice_id, actor.office_id, actor.roster_id):
                visit = self._visit(key)
                if self._staff(visit, CANCEL) != actor:
                    raise RegistryAccessDenied()
                work = self._work(visit)
                if not work or work["state"] in ("cancelled", "released"):
                    continue
                view = self._view(visit, work, now)
                if work["state"] == "queued" and event != "cancel_window":
                    continue
                items.append({
                    "thread": key, "event": event, "state": view["state"], "tier": 3,
                    "deadline": view["deadline"], "cancel_until": view.get("cancel_until"),
                    "can_cancel": view.get("can_cancel", False),
                })
            return items

    def advance(self, key):
        """One internal scheduler pass. A missed or interrupted window never causes a send."""
        with self.store.transaction():
            visit = self._visit(key)
            work = self._work(visit)
            now = self._time()
            threshold, deadline = visit.clocks()
            if now < threshold or (work and work["state"] in ("cancelled", "released", "expired", "stopped")):
                return self._view(visit, work, now)
            if now >= deadline:
                work = {"state": "expired"}
                self._write(visit, work, now, "expired", raise_work=True)
                return self._view(visit, work, now)
            try:
                blocked = self._current(visit, work)
            except (ApiFault, RegistryAccessDenied):
                if not work:
                    raise
                self._write(visit, {"state": "stopped"}, now, "review_changed", raise_work=True)
                return self._view(visit, {"state": "stopped"}, now)
            roster = _roster(work)
            edition = {} if roster is rehearsal.RehearsalRoster.ORIGINAL else {"rehearsal_roster": roster.value}
            if not work:
                work = {"state": "waiting"}
            if blocked:
                if work["state"] != "held":
                    work = {"state": "held", **edition}
                    self._write(visit, work, now, "other_hold", raise_work=True)
            elif work["state"] in ("waiting", "held"):
                work = {"state": "needs_attestation", **edition}
                self._write(visit, work, now, "threshold_reached")
            elif work["state"] == "queued" and now >= datetime.fromisoformat(work["cancel_until"]):
                self._release(visit, work, now)
            return self._view(visit, work, now)

    def _ready(self, visit, now, states):
        work = self._work(visit)
        threshold, deadline = visit.clocks()
        if (not work or work["state"] not in states or not threshold <= now < deadline
                or now < datetime.fromisoformat(work["updated"]) or self._current(visit, work)):
            raise ApiFault(409, "action_held")
        return work

    def attest(self, key, decision):
        closed_fields(decision, {"review_id", "visit_ref", "identity_verified", "final_signed", "basis"})
        if (type(decision["identity_verified"]) is not bool or type(decision["final_signed"]) is not bool
                or decision["basis"] not in BASES + (None,)):
            raise ApiFault(400, "invalid_request")
        with self.store.transaction():
            visit = self._visit(key)
            actor = self._staff(visit, ATTEST)
            now = self._time()
            if (decision["review_id"], decision["visit_ref"]) != (visit.review, visit.visit):
                raise ApiFault(409, "action_held")
            work = self._ready(visit, now, ("needs_attestation", "refused"))
            proof = {
                **decision, "id": str(uuid4()), "link_id": visit.link, "thread_id": key,
                "actor": actor.roster_id, "role": actor.role, "at": now.isoformat(),
            }
            signed = decision["identity_verified"] and decision["final_signed"] and decision["basis"] in BASES
            work["state"] = "attested" if signed else "refused"
            self.store.record_decision(proof["id"], self._seal("decision", self._binding(visit), proof))
            if signed:
                work["attestation"] = proof
            if self._staff(visit, ATTEST) != actor:
                raise RegistryAccessDenied()
            self._write(visit, work, now, work["state"], actor=actor, raise_work=not signed)
            return self._view(visit, work, now)

    def _decision(self, visit, work):
        proof = work["attestation"]
        saved = self._open("decision", self._binding(visit), self.store.decision(proof["id"]))
        if (saved != proof or proof["identity_verified"] is not True or proof["final_signed"] is not True
                or proof["basis"] not in BASES or proof["visit_ref"] != visit.visit
                or proof["link_id"] != visit.link or proof["review_id"] != visit.review):
            raise ApiFault(409, "action_held")
        return proof

    def queue(self, key, attestation_id, entry):
        """Only the explicit human entry may supply diagnoses, modifiers, pointers or codes."""
        with self.store.transaction():
            visit = self._visit(key)
            actor = self._staff(visit, ENTER)
            now = self._time()
            work = self._ready(visit, now, ("attested",))
            proof = self._decision(visit, work)
            if attestation_id != proof["id"]:
                raise ApiFault(409, "action_held")
            until = now + timedelta(minutes=visit.cancel_minutes)
            if until >= visit.clocks()[1]:
                self._write(visit, {"state": "stopped"}, now, "no_cancel_window", raise_work=True)
                return self._view(visit, {"state": "stopped"}, now)
            case = _entry(visit, entry, actor, now)
            charge, _ = _claim(case, proof, now, work)
            work.update(state="queued", case=case, charge={"id": str(uuid4()), **charge.provenance()},
                        cancel_until=until.isoformat(), queued_at=now.isoformat(),
                        profile=self.tokens.fingerprint("filing_profile", self.settings))
            if self._staff(visit, ENTER) != actor:
                raise RegistryAccessDenied()
            self._write(visit, work, now, "cancel_window", actor=actor)
            return self._view(visit, work, now)

    def cancel(self, key):
        with self.store.transaction():
            visit = self._visit(key)
            actor = self._staff(visit, CANCEL)
            work = self._work(visit)
            now = self._time()
            if work and work["state"] == "cancelled":
                return self._view(visit, work, now)
            if not work or work["state"] != "queued" or now >= datetime.fromisoformat(work["cancel_until"]):
                raise ApiFault(409, "action_held")
            work.update(state="cancelled", cancelled_by=actor.roster_id)
            self._write(visit, work, now, "cancelled", actor=actor)
            return self._view(visit, work, now)

    def _release(self, visit, work, now):
        proof = self._decision(visit, work)
        charge, claim = _claim(work["case"], proof, now, work)
        if ({"id": work["charge"]["id"], **charge.provenance()} != work["charge"]
                or self.tokens.fingerprint("filing_profile", self.settings) != work["profile"]
                or not self.store.window_recorded(visit.thread, visit.owner, work["queued_at"], work["cancel_until"])):
            raise ApiFault(409, "action_held")
        control = self.store.next_control()
        billing._validate_control(control)
        envelope = billing._test_envelope(self.settings, [claim], control)
        redacted, phi = freeze_837p(envelope, control_number=control, now=now.astimezone(ZONE))
        submission = str(uuid4())
        snapshot = str(uuid4())
        private = {
            "submission": submission, "phi": phi, "attestation": proof, "charge": work["charge"],
            "tier": 3, "queued_at": work["queued_at"], "cancel_until": work["cancel_until"],
            "released_at": now.isoformat(), "hold_id": visit.hold,
        }
        sealed = self._seal("snapshot", snapshot, private)
        redacted.update(snapshot=snapshot, snapshot_sha256=sha256(sealed).hexdigest())
        self.store.snapshot(snapshot, sealed)
        self.store.redacted(submission, redacted)
        payload, _ = self._reconstruct(submission)
        billing.validate_test_batch(payload)
        transition = {
            "record_kind": "transition", "contract": "openpractice-thread", "contract_version": "1.0",
            "transition_id": str(uuid4()), "thread_id": visit.thread,
            "from_station": "seen", "from_condition": "held", "release_hold_id": visit.hold,
            "to_station": "charged", "to_condition": "moving", "fd5_tier": "tier_3",
            "effective_at": now.isoformat(), "recorded_at": now.isoformat(), "left_building": False,
            "actor_type": "shipped_rule", "actor_ref": "filing_clock",
            "justifying_fact": {"kind": "manual_charge", "ref": work["charge"]["id"]},
        }
        if not load_validator(self.schema, THREAD_DIGEST).is_valid(transition):
            raise ApiFault(409, "action_held")
        self.store.move(transition)
        work.update(state="released", submission=submission, sha256=sha256(payload).hexdigest())
        self._write(visit, work, now, "released")

    def _reconstruct(self, submission):
        try:
            redacted = self.store.billing(submission)
            ref = redacted["snapshot"]
            if not isinstance(ref, str) or str(UUID(ref)) != ref:
                raise ApiFault(409, "action_held")
            sealed = self.store.restricted(ref)
            if not sealed or sha256(sealed).hexdigest() != redacted["snapshot_sha256"]:
                raise ApiFault(409, "action_held")
            private = self._open("snapshot", ref, sealed)
            if private["submission"] != submission:
                raise ApiFault(409, "action_held")
            payload = render_frozen_837p(redacted, private["phi"], metadata_keys=("snapshot", "snapshot_sha256"))
            return payload, private
        except (KeyError, TypeError, ValueError):
            raise ApiFault(409, "action_held") from None

    def reconstruct(self, key):
        with self.store.transaction():
            visit = self._visit(key)
            actor = self._staff(visit, EVIDENCE)
            work = self._work(visit)
            if not work or work["state"] != "released":
                raise ApiFault(409, "action_held")
            submission = work["submission"]
            payload, private = self._reconstruct(submission)
            if (sha256(payload).hexdigest() != work["sha256"] or private["charge"] != work["charge"]
                    or private["attestation"] != work["attestation"]):
                raise ApiFault(409, "action_held")
            if self._staff(visit, EVIDENCE) != actor:
                raise RegistryAccessDenied()
            self.store.event(key, "reconstructed", actor.roster_id, self._time().isoformat())
            return payload, work["sha256"], private
