"""Explicit EHR patient linking. Peer admission and journal storage are separate ports."""

from copy import deepcopy
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from uuid import UUID, uuid4

from open_practice.ehr_contract import VERSION, EhrRefusal, call_peer, load_validator, require_version

from .context import RegistryAccessDenied, authorize_registry_action
from .patients import DEMOGRAPHICS, parse_registration
from .transport import ApiFault, closed_fields, opaque_id


CONTRACT = "openpractice-ehr-patient-link"
DIGEST = "82d87592de7101a5aa0ac4a4c926a4c5ebced906f48508ca4961685905f600a3"
LINK_CAPABILITY = "patient.ehr.link"


@dataclass(frozen=True)
class LinkRoute:
    practice_id: str
    office_id: str
    practice_issuer: str
    ehr_issuer: str

    def __post_init__(self):
        for issuer in (self.practice_issuer, self.ehr_issuer):
            if not isinstance(issuer, str) or issuer != issuer.strip() or not 3 <= len(issuer) <= 255:
                raise EhrRefusal()
        if self.practice_issuer == self.ehr_issuer:
            raise EhrRefusal()


@dataclass(frozen=True)
class PeerAccess:
    """Authenticated transport metadata, never read from an inbound message."""

    route: LinkRoute
    subject: str
    purpose: str
    role: str
    contract: str
    version: str
    digest: str


def _validate(validator, message, kind):
    if not isinstance(message, dict):
        raise EhrRefusal()
    require_version(message.get("contract_version"))
    if message.get("message_type") != kind or not validator.is_valid(message):
        raise EhrRefusal()


def _reference(issuer, namespace, value):
    return {"issuer": issuer, "namespace": namespace, "value": value}


def _snapshot(patient):
    # Never copy a whole registry document (guarantors, coverages, internal notes).
    fields = {key: patient[key] for key in DEMOGRAPHICS if patient.get(key) is not None}
    parsed = parse_registration(fields)
    result = {key: parsed[key] for key in fields}
    name = result["legal_name"]
    if "single" in name:
        result["legal_name"] = {"given": [name["single"]]}
    for field in ("gender_identity", "pronouns"):
        if field in result:
            result[field] = {"text": result[field]}
    result["administrative_status"] = "active" if patient["active"] else "inactive"
    return result


def _display(snapshot):
    name = snapshot["legal_name"]
    parts = [*name.get("given", []), name.get("family"), name.get("suffix")]
    return {
        "name": " ".join(part for part in parts if part),
        "birth_date": snapshot["birth_date"],
        "administrative_sex": snapshot["administrative_sex"],
    }


def _result(validator, route, sent, reply):
    return _correlated_result(validator, route, sent, sent["payload"]["demographic_version"], reply)


def _correlated_result(validator, route, sent, version, reply):
    _validate(validator, reply, "link.result")
    target = reply["subject"].get("ehr_patient")
    selected = sent["subject"].get("ehr_patient")
    if (reply["issuer"] != route.ehr_issuer or reply["link_id"] != sent["link_id"]
            or reply.get("correlation_id") != sent["message_id"] or UUID(reply["message_id"]) == UUID(sent["message_id"])
            or reply["subject"]["openpractice_patient"] != sent["subject"]["openpractice_patient"]
            or (selected and selected != target)
            or (target and (target["issuer"] != route.ehr_issuer or target["namespace"] != "openchart"))):
        raise EhrRefusal()
    body = reply["payload"]
    outcome = body["result"]
    if outcome == "linked":
        if (not target or set(body) != {"result", "applied_version"}
                or type(body["applied_version"]) is not int
                or body["applied_version"] != version):
            raise EhrRefusal()
        return "active"
    if outcome == "identity_review" and set(body) == {"result", "review_id", "review_reason"}:
        return "identity_review"
    if outcome == "refused" and set(body) == {"result", "refuse_reason"}:
        return "refused"
    raise EhrRefusal()


class RevisionRejected(ApiFault):
    """The admitted adapter proved the request never applied and cannot apply later."""

    def __init__(self, link_id, message_id):
        super().__init__(409, "refresh_search")
        self.link_id = link_id
        self.message_id = message_id


class PatientLinks:
    """Registry staff actions for an explicitly configured synthetic route.

    The caller provides trusted session and patient lookups, a scoped peer and
    a transactional journal. No browser-supplied actor, issuer or snapshot.
    """

    def __init__(self, route, *, session, patient, peer, journal, tokens, schema_path, as_of=None):
        self.route = route
        self.session = session
        self.patient = patient
        self.peer = peer
        self.journal = journal
        self.tokens = tokens
        self.schema_path = schema_path
        self.as_of = as_of

    def snapshot(self, patient):
        if self.as_of is None:
            # Only standalone link trials without a registry party have no dated records.
            if "party_id" in patient:
                raise EhrRefusal()
            return _snapshot(patient)
        from .ehr_snapshot import registry_snapshot
        return registry_snapshot(patient, self.as_of())

    def _actor(self, required=LINK_CAPABILITY):
        user, grant = self.session()
        for capability in ("patient.read", required):
            actor = authorize_registry_action(
                user, grant, practice_id=self.route.practice_id,
                office_id=self.route.office_id, capability=capability,
            )
        return actor

    def _admit(self, patient_id):
        access = call_peer(self.peer.access, patient_id)
        validator = self._admit_channel(access)
        if access.subject != patient_id:
            raise EhrRefusal("unauthorized")
        return validator

    def _admit_channel(self, access):
        if (not isinstance(access, PeerAccess) or access.route != self.route
                or access.purpose != "patient_link"
                or access.role != "integration"):
            raise EhrRefusal("unauthorized")
        require_version(access.version)
        if access.contract != CONTRACT or access.digest != DIGEST:
            raise EhrRefusal()
        return load_validator(self.schema_path, DIGEST)

    def _patient_record(self, patient_id):
        patient, version = self.patient(self.route.practice_id, patient_id)
        if (patient["practice_id"] != self.route.practice_id or patient["office_id"] != self.route.office_id
                or patient["patient_id"] != patient_id or patient["active"] is not True):
            raise RegistryAccessDenied("Registry access denied.")
        return patient, version

    def _projection(self, selection):
        patient, version = self._patient_record(selection["patient_id"])
        if type(version) is not int or version < 1:
            raise EhrRefusal()
        return patient, version, self.snapshot(patient)

    def _chart(self, selection, *, linked=None):
        patient_id = selection["patient_id"]
        target = selection.get("ehr_patient_id")
        if linked is None:
            # Refuse a known out-of-scope creation before saving a durable approval.
            allowed = getattr(self.peer, "can_create", None)
            if not target and allowed is not None and not allowed(patient_id):
                raise ApiFault(409, "action_held")
            chart = call_peer(self.peer.demographics, patient_id, target) if target else None
        else:
            lookup = getattr(self.peer, "linked_demographics", None)
            if not callable(lookup) or not target:
                raise EhrRefusal()
            chart = call_peer(lookup, patient_id, linked, target)
        if target and (not isinstance(chart, dict) or chart.get("id") != target
                       or chart.get("issuer") != self.route.ehr_issuer or chart.get("namespace") != "openchart"
                       or not chart.get("revision") or not chart.get("name")
                       or "birth_date" not in chart or "administrative_sex" not in chart):
            raise EhrRefusal()
        if target:
            for key in ("name", "birth_date", "administrative_sex"):
                if chart[key] is not None and not isinstance(chart[key], str):
                    raise EhrRefusal()
            if not chart["name"].strip() or type(chart["revision"]) not in (str, int):
                raise EhrRefusal()
        return deepcopy(chart)

    def _read(self, selection):
        patient, version, snapshot = self._projection(selection)
        chart = self._chart(selection)
        return snapshot, version, chart, self._fingerprint(selection, patient, version, snapshot, chart)

    def _fingerprint(self, selection, patient, version, snapshot, chart):
        return self.tokens.fingerprint("ehr_comparison", [
            selection, patient["revision"], version, snapshot, chart,
        ])

    def _verify_comparison(self, actor, patient_id):
        if self._actor() != actor:
            raise RegistryAccessDenied("Registry access denied.")
        self._admit(patient_id)

    def preview(self, request):
        closed_fields(request, {"patient_id", "mode"}, {"ehr_patient_id"})
        selection = {"mode": request["mode"], "patient_id": opaque_id(request["patient_id"])}
        if request["mode"] == "link_existing":
            selection["ehr_patient_id"] = opaque_id(request.get("ehr_patient_id"))
        elif request["mode"] != "create_new" or "ehr_patient_id" in request:
            raise ApiFault(400, "invalid_request")

        actor = self._actor()
        self._admit(selection["patient_id"])
        snapshot, version, chart, fingerprint = self._read(selection)
        self._verify_comparison(actor, selection["patient_id"])
        ticket = self._comparison(selection, fingerprint, snapshot, version, actor)
        return self._view(ticket, selection["mode"], snapshot, chart)

    def _view(self, ticket, mode, snapshot, chart):
        return {
            "comparison": ticket, "mode": mode, "practice": _display(snapshot),
            "ehr": {k: chart[k] for k in ("name", "birth_date", "administrative_sex")} if chart else None,
            "ehr_issuer": self.route.ehr_issuer,
        }

    def _binding(self, sent, actor, fingerprint):
        return self.tokens.fingerprint("ehr_link_approval", [
            asdict(self.route), asdict(actor), fingerprint, DIGEST, sent,
        ])

    def _comparison(self, selection, fingerprint, snapshot, version, actor):
        # A new five-minute comparison never grants a new delivery identity while
        # the peer may already have committed the previous request.
        last = self.journal.latest_attempt(self.route, selection["patient_id"])
        ticket = {"selection": selection, "fingerprint": fingerprint, "previous": last and last["link_id"]}
        if last and last["held"]:
            raise ApiFault(409, "action_held")
        if last and last["pending"]:
            ticket.update({field: last[field] for field in ("link_id", "message_id", "issued_at")})
            sent = self._request(ticket, snapshot, version, actor)
            if last["binding"] != self._binding(sent, actor, fingerprint):
                raise EhrRefusal("version_content_conflict")
        else:
            ticket.update(
                link_id=str(uuid4()), message_id=str(uuid4()), issued_at=datetime.now(timezone.utc).isoformat(),
            )
        return self.tokens.seal("ehr_link", [asdict(self.route), asdict(actor)], ticket)

    def _approve(self, ticket, sent, actor):
        # The journal serializes this read and insert. Two tabs may have
        # compared the same records before either signed.
        last = self.journal.latest_attempt(self.route, ticket["selection"]["patient_id"])
        if last and last["held"]:
            raise ApiFault(409, "action_held")
        binding = self._binding(sent, actor, ticket["fingerprint"])
        if last and last["link_id"] == sent["link_id"]:
            if not last["pending"]:
                raise ApiFault(409, "refresh_search")
            if last["binding"] != binding:
                raise EhrRefusal("version_content_conflict")
            return
        if (last and last["pending"]) or ticket.get("previous") != (last and last["link_id"]):
            raise ApiFault(409, "refresh_search")
        self.journal.approve(sent, actor, ticket["fingerprint"], self.route.ehr_issuer, binding)

    def _request(self, ticket, snapshot, version, actor):
        selection = ticket["selection"]
        subject = {"openpractice_patient": _reference(
            self.route.practice_issuer, "openpractice", selection["patient_id"],
        )}
        payload = {"mode": selection["mode"], "demographic_version": version, "snapshot": snapshot}
        if selection["mode"] == "link_existing":
            subject["ehr_patient"] = _reference(self.route.ehr_issuer, "openchart", selection["ehr_patient_id"])
            payload["confirmed_by"] = actor.roster_id
        return {
            "contract": CONTRACT, "contract_version": VERSION, "issuer": self.route.practice_issuer,
            "message_type": "link.request", "issued_at": ticket["issued_at"], "link_id": ticket["link_id"],
            "message_id": ticket["message_id"], "subject": subject, "payload": payload,
        }

    def _current(self, ticket, actor):
        snapshot, version, chart, digest = self._read(ticket["selection"])
        if digest != ticket["fingerprint"]:
            raise ApiFault(409, "refresh_search")
        self._verify_comparison(actor, ticket["selection"]["patient_id"])
        return snapshot, version, chart

    @staticmethod
    def _require_rejection(rejection, request, existing):
        # A timeout, missing reply or generic 409 never proves a terminal
        # no-write. Only an existing chart has a revision precondition.
        if (not existing or rejection.link_id != request["link_id"]
                or rejection.message_id != request["message_id"]):
            raise EhrRefusal() from None

    def _exchange(self, sent, chart):
        try:
            return call_peer(self.peer.exchange, deepcopy(sent), if_match=chart["revision"] if chart else None)
        except RevisionRejected as rejection:
            self._require_rejection(rejection, sent, chart is not None)
            self._admit(sent["subject"]["openpractice_patient"]["value"])
            with self.journal.transaction():
                self.journal.reject_revision(sent["link_id"])
            raise

    def confirm(self, request):
        closed_fields(request, {"comparison", "confirmed"})
        if request["confirmed"] is not True:
            raise ApiFault(400, "invalid_request")
        actor = self._actor()
        ticket = self.tokens.open(request["comparison"], "ehr_link", [asdict(self.route), asdict(actor)])
        patient_id = ticket["selection"]["patient_id"]
        validator = self._admit(patient_id)
        with self.journal.transaction():
            snapshot, version, chart = self._current(ticket, actor)
            if saved := self.journal.receipt(ticket["link_id"]):
                return saved
            sent = self._request(ticket, snapshot, version, actor)
            _validate(validator, sent, "link.request")
            self._approve(ticket, sent, actor)

        # The peer checks the displayed revision atomically with the link.
        reply = deepcopy(self._exchange(sent, chart))
        self._admit(patient_id)
        state = _result(validator, self.route, sent, reply)
        with self.journal.transaction():
            self._current(ticket, actor)
            if saved := self.journal.receipt(ticket["link_id"], reply=reply):
                return saved
            last = self.journal.latest_attempt(self.route, patient_id)
            if not last or last["link_id"] != sent["link_id"] or not last["pending"]:
                raise ApiFault(409, "refresh_search")
            return self.journal.record(sent, reply, state)

    def _before_replay(self, approval):
        self._projection({"patient_id": approval["patient"]})

    def _replay_result(self, approval):
        # Transport readback only. No replacement link.request, snapshot or new
        # protocol message. Replay only the original result or proved rejection.
        lookup = getattr(self.peer, "read_result", None)
        if not callable(lookup):
            raise EhrRefusal()
        return call_peer(lookup, approval["patient"], approval["link_id"], approval["message_id"])

    def _verify_recovery(self, actor, selection, chart, digest):
        if self._actor() != actor:
            raise RegistryAccessDenied("Registry access denied.")
        current = self._projection(selection)
        if digest is not None and self._fingerprint(selection, *current, chart) != digest:
            raise ApiFault(409, "refresh_search")

    def _recovery_admission(self, actor, patient_id):
        validator = self._admit(patient_id)
        if self._actor() != actor:
            raise RegistryAccessDenied("Registry access denied.")
        return validator

    @staticmethod
    def _approved_selection(approval):
        selection = {"patient_id": approval["patient"], "mode": approval["mode"]}
        if selection["mode"] == "link_existing":
            selection["ehr_patient_id"] = approval["subject"]["ehr_patient"]["value"]
        return selection

    def compare_pending(self, request):
        """Reopen the signer's undelivered request after reload or ticket expiry."""
        closed_fields(request, {"patient_id", "link_id"})
        patient_id, link_id = opaque_id(request["patient_id"]), opaque_id(request["link_id"])
        actor = self._actor()
        self._recovery_admission(actor, patient_id)
        with self.journal.transaction():
            approval = self.journal.recovery_reference(patient_id, actor)
            if approval["state"] != "pending" or approval["link_id"] != link_id:
                raise ApiFault(409, "refresh_search")

        selection = self._approved_selection(approval)
        snapshot, version, chart, fingerprint = self._read(selection)
        self._verify_comparison(actor, patient_id)
        with self.journal.transaction():
            # The peer read ran without the journal lock. A receipt may have
            # arrived meanwhile. Never fall through to minting a new request.
            if self.journal.current_approval(approval, actor)["state"] != "pending":
                raise ApiFault(409, "refresh_search")
            ticket = self._comparison(selection, fingerprint, snapshot, version, actor)
        return self._view(ticket, selection["mode"], snapshot, chart)

    def reconcile(self, request):
        """Recover the latest initial decision by reference on a durable journal."""
        closed_fields(request, {"patient_id"})
        patient_id = opaque_id(request["patient_id"])
        actor = self._actor()
        validator = self._recovery_admission(actor, patient_id)
        with self.journal.transaction():
            # A confirmation may have timed out before it reached this site.
            # Only a verified empty journal permits returning to selection.
            # Match confirmation's lock order across the two connections.
            self._verify_retry(actor, patient_id)
            if self.journal.latest_attempt(self.route, patient_id) is None:
                return {"status": "no_request"}
            approval = self.journal.recovery_reference(patient_id, actor, include_rejection=True)
            # Only a correlated terminal no-write can release selection after
            # a lost rejection. Preserve the refusal and never send it again.
            if approval["state"] == "revision_rejected":
                return {"status": "revision_rejected"}

        reply = state = None
        if approval["state"] == "pending":
            self._before_replay(approval)
            try:
                result = self._replay_result(approval)
            except RevisionRejected as rejection:
                self._require_rejection(rejection, approval, approval["mode"] == "link_existing")
                self._recovery_admission(actor, patient_id)
                with self.journal.transaction():
                    self._verify_retry(actor, patient_id)
                    return self.journal.recover_rejection(approval, actor)
            reply = deepcopy(result)
            self._recovery_admission(actor, patient_id)
            if reply is not None:
                state = _correlated_result(validator, self.route, approval, approval["version"], reply)

        selection = self._approved_selection(approval)
        current = self._projection(selection)
        self._recovery_admission(actor, patient_id)
        chart = digest = None
        if state == "active":
            # A competing receipt or revocation can arrive during lookup.
            # Check before reading the chart and again at the guarded write.
            with self.journal.transaction():
                pending = self.journal.current_approval(approval, actor)["state"] == "pending"
            if pending:
                chart = self._chart(selection)
                digest = self._fingerprint(selection, *current, chart)
        with self.journal.transaction():
            self._verify_recovery(actor, selection, chart, digest)
            return self.journal.reconcile(approval, actor, reply, state, digest)

    def compare_recovered(self, request):
        """Show both current records for an already linked, locally held result."""
        closed_fields(request, {"patient_id"})
        return self._recompare(opaque_id(request["patient_id"]), self._actor(), None)

    def confirm_recovered(self, request):
        closed_fields(request, {"comparison", "confirmed"})
        if request["confirmed"] is not True:
            raise ApiFault(400, "invalid_request")
        actor = self._actor()
        ticket = self.tokens.open(request["comparison"], "ehr_link_recheck", [asdict(self.route), asdict(actor)])
        return self._recompare(ticket["patient_id"], actor, ticket)

    def _verify_retry(self, actor, patient_id):
        if self._actor() != actor:
            raise RegistryAccessDenied("Registry access denied.")
        self._patient_record(patient_id)

    def _recompare(self, patient_id, actor, ticket):
        self._recovery_admission(actor, patient_id)
        with self.journal.transaction():
            if ticket is not None:
                # A saved decision needs current access, but reading it must
                # not advance a projection or record a new comparison.
                self._verify_retry(actor, patient_id)
            row = self.journal.recheck_reference(patient_id, actor, ticket)
            if row["state"] == "active":
                return self.journal.receipt(row["link_id"])
        selection = dict(patient_id=patient_id, mode="link_existing", ehr_patient_id=row["target"]["value"])
        current = self._projection(selection)
        _, version, snapshot = current
        self._recovery_admission(actor, patient_id)
        # Only use the original peer binding. A concurrent decision or a
        # revocation can arrive while we prepare the current projection.
        with self.journal.transaction():
            self._verify_recovery(actor, selection, None, None)
            current_row = self.journal.recheck_reference(patient_id, actor, ticket, original=row)
            if current_row["state"] == "active":
                return self.journal.receipt(current_row["link_id"])
        chart = self._chart(selection, linked=row["link_id"])
        validator = self._recovery_admission(actor, patient_id)
        fingerprint = self._fingerprint(selection, *current, chart)
        with self.journal.transaction():
            self._verify_recovery(actor, selection, chart, fingerprint)
            latest = self.journal.recheck_reference(patient_id, actor, ticket, original=row)
            if ticket is not None:
                if latest["state"] == "active":
                    return self.journal.receipt(latest["link_id"])
                if fingerprint != ticket["fingerprint"]:
                    raise ApiFault(409, "refresh_search")
                if not chart["birth_date"] or chart["birth_date"] != snapshot["birth_date"]:
                    raise ApiFault(409, "action_held")
                return self.journal.confirm_recovered(latest, ticket, actor, version, snapshot, validator)
        content = dict(patient_id=patient_id, link_id=row["link_id"], binding=row["binding"],
                       reply_digest=row["reply_digest"], fingerprint=fingerprint, decision_id=str(uuid4()))
        handle = self.tokens.seal("ehr_link_recheck", [asdict(self.route), asdict(actor)], content)
        return self._view(handle, "comparison_required", snapshot, chart)
