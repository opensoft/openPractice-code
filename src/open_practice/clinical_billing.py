"""Isolated EB-15 bridge for the synthetic Desk controllers.

The test installation supplies ClinicalChanges in server request context. All
participating writers serialize against its journal. No transport, credential,
chart pointer or journal is selected by the browser.
"""

from contextlib import contextmanager
from decimal import Decimal, InvalidOperation
from hashlib import sha256

from open_practice import test_subscriber_roster as rehearsal
from open_practice.billing import CHART_SOURCES, _payer_sex, billing_facts
from open_practice.claim_follow_up import Submission
from open_practice.frozen_837p import load_frozen_json
from open_practice.registry.patients import parse_identity
from open_practice.test_subscriber_roster import RehearsalRoster
from open_practice.mock_openchart import _linked_patient, read_mock_source
from open_practice.registry.clinical_changes import CAPTURE, REVIEW, SUBMIT, ClinicalChanges
from open_practice.registry.context import RegistryAccessDenied
from open_practice.registry.tokens import canonical_json
from open_practice.registry.transport import ApiFault


OPTION = "open_practice_mock_clinical_review"
STAMP = "clinical_review_sha256"
HELD = "This charge needs clinical review before release."


def _journal():
    import frappe

    config = frappe.conf
    changes = getattr(frappe.local, "clinical_changes", None)
    if ("ehr_exchange" in config or config.get("open_practice_novitas_test") != 1 or config.get(OPTION) != 1
            or "open_practice_mock_clinical_facts" not in config or not isinstance(changes, ClinicalChanges)
            or changes.links.session()[0] != frappe.session.user
            or config.get("open_practice_novitas_registry") is not None
            or config.get("open_practice_novitas_roster_mode", "rehearsal") != "rehearsal"):
        # The isolated mock link uses a synthetic subscriber, never a registry patient ID.
        raise RegistryAccessDenied()
    return changes


def _tracked(case):
    import frappe

    # Never strip an existing review binding on cutover. New reads belong to the exchange.
    return bool(case.get(STAMP)) or (
        case.get("charge_source") != "Manual" and "ehr_exchange" not in frappe.conf and OPTION in frappe.conf
    )


def _authorized_link(changes, reference, capability, roster):
    link = _linked_patient(reference)
    patient = changes.active_patient(link, capability)
    try:
        identity = parse_identity(patient["legal_name"], patient["birth_date"])
        _payer_sex(roster.get_subscriber(link.practice_patient[2]), {
            "legal_name_key": identity["match_key"], "birth_date": identity["birth_date"],
            "administrative_sex": patient["administrative_sex"],
        })
    except (KeyError, ValueError):
        raise RegistryAccessDenied() from None
    return link


def _check(changes, case, *, capture=False, roster=None):
    roster = roster or rehearsal.CURRENT
    reference = case["chart_encounter_ref"]
    expected = _authorized_link(changes, reference, CAPTURE if capture else SUBMIT, roster)
    facts, message, link = read_mock_source(reference)
    if link != expected or case.get("charge_source") == "Manual":
        raise RegistryAccessDenied()
    if not capture and (
        facts.subscriber_ref != case["subscriber_ref"] or facts.revision != case["chart_revision"]
        or str(facts.service_date) != str(case["service_date"])
    ):
        raise RegistryAccessDenied()
    payload = message["payload"]
    lines = [[row.get("procedure_code"), str(row.get("units")), str(Decimal(str(row.get("charge"))).normalize()),
              row.get("modifiers") or "", str(row.get("diagnosis_pointers") or "")]
             for row in case["charges"]]
    procedures = [p["id"] for p in payload.get("procedures", [])]
    if procedures and [(line[0], line[1]) for line in lines] != [(code, str(qty)) for code, qty in facts.procedures]:
        raise RegistryAccessDenied()
    inputs = [reference, facts.revision, case.get("source_appointment") or "", case.get("place_of_service") or "", lines]
    if roster is not RehearsalRoster.ORIGINAL:
        inputs.append(roster.value)
    binding = changes.check_charge(link, case["name"], payload, procedures or [None] * len(lines), inputs,
                                   case.get(STAMP), capture=capture)
    return facts, binding


@contextmanager
def _locked():
    import frappe

    frappe.flags.disable_traceback = True
    try:
        changes = _journal()
        with changes.store.transaction():
            yield changes
            if _journal() is not changes:
                raise RegistryAccessDenied()
    except (ApiFault, RegistryAccessDenied, InvalidOperation):
        frappe.throw(HELD)


def capture(case):
    if _tracked(case):
        with _locked() as changes:
            facts, binding = _check(changes, case, capture=True)
            return facts, binding[2]
    return billing_facts(case["chart_encounter_ref"]), None


@contextmanager
def comparing(case, batch):
    """An ended link can still identify a submission, but cannot authorize a current read."""
    if not _tracked(case):
        yield True
        return
    try:
        changes = _journal()
    except RegistryAccessDenied:
        yield False
        return
    with changes.store.transaction():
        try:
            frozen = load_frozen_json(batch.frozen_billing)
            if not isinstance(frozen, dict) or case.claim_batch != batch.name:
                raise RegistryAccessDenied()
            roster, rows = _bound_roster(batch.name, frozen.get(STAMP))
            if not any(row.name == case.name and row[STAMP] == case.get(STAMP) for row in rows):
                raise RegistryAccessDenied()
            link = _authorized_link(changes, case.chart_encounter_ref, REVIEW, roster)
            allowed = link.practice_patient[2] == case.subscriber_ref
        except (ApiFault, RegistryAccessDenied, ValueError):
            allowed = False
        yield allowed


@contextmanager
def releasing(cases):
    """Keep the withdrawal lock through validation and creation of both frozen records."""
    selected = [case for case in cases if _tracked(case)]
    if not selected:
        yield None
        return
    with _locked() as changes:
        for case in selected:
            _check(changes, case)
        yield _commitment(selected, rehearsal.CURRENT)


def _commitment(cases, roster):
    # Preserve the original digest only for batches frozen before the name marker.
    rows = sorted((c["name"], c[STAMP]) for c in cases)
    value = rows if roster is RehearsalRoster.ORIGINAL else [roster.value, rows]
    return sha256(canonical_json(value)).hexdigest()


def _bound_roster(batch_name, commitment):
    import frappe

    rows = frappe.get_all("OpenPractice Billing Case",
                          filters={"claim_batch": batch_name, STAMP: ["is", "set"]}, fields=["name", STAMP])
    # Choose the roster from the frozen commitment, never from a supplied name.
    roster = next((r for r in RehearsalRoster if _commitment(rows, r) == commitment), None)
    if not rows or roster is None:
        raise RegistryAccessDenied()
    return roster, rows


def exchange_digest(cases):
    """Commit only a digest to the redacted record, never the linked chart references."""
    if any(c.get("charge_source") not in (*CHART_SOURCES, "Manual") for c in cases):
        raise ValueError(HELD)
    linked = sorted(
        [case["name"], case["chart_encounter_ref"], case["chart_revision"], case["subscriber_ref"]]
        for case in cases if case.get("charge_source") != "Manual"
    )
    if not linked:
        raise ValueError(HELD)
    return sha256(canonical_json(linked)).hexdigest()


def _check_exchange(batch, expected):
    import frappe

    if "ehr_exchange" not in frappe.conf:
        raise ValueError(HELD)
    from .ehr_site import require_current

    cases = frappe.get_all(
        "OpenPractice Billing Case", filters={"claim_batch": batch.name, "docstatus": 1},
        fields=["name", "charge_source", "chart_encounter_ref", "chart_revision", "subscriber_ref"],
    )
    if len(cases) != batch.claim_count or exchange_digest(cases) != expected:
        raise ValueError(HELD)
    for case in cases:
        if case.get("charge_source") != "Manual":
            require_current(case.chart_encounter_ref, case.chart_revision)


def compare_exchange(case, submitted):
    from .ehr_site import comparison_facts

    unavailable = {"status": "unavailable", "current": []}
    try:
        facts = comparison_facts(case.chart_encounter_ref, case.chart_revision)
    except (ValueError, OSError):
        return unavailable
    if facts is None:
        return {"status": "no_billable_facts", "current": []}
    if facts.subscriber_ref != case.subscriber_ref:
        return unavailable
    current = [code if len(code) == 3 or "." in code else code[:3] + "." + code[3:] for code in facts.diagnoses]
    return {"current": current, "status": "unchanged" if submitted == current else "changed"}


@contextmanager
def before_upload(batch, *, portal_reference=None):
    """Recheck a frozen file until the first portal reference. Historical reads stay independent."""
    import frappe

    if batch.portal_reference:
        if batch.upload_file_sha256 != batch.file_sha256:
            frappe.throw("The recorded transmission does not match this submission.")
        yield
        return
    try:
        frozen = load_frozen_json(batch.frozen_billing)
    except ValueError:
        frappe.throw(HELD)
    if not isinstance(frozen, dict):
        frappe.throw(HELD)
    commitment = frozen.get(STAMP)
    if "exchange_review_sha256" in frozen:
        _check_exchange(batch, frozen["exchange_review_sha256"])
    elif "ehr_exchange" in frappe.conf and frappe.db.exists(
        "OpenPractice Billing Case", {"claim_batch": batch.name, "chart_revision": ["is", "set"]},
    ):
        # A pre-cutover unsent file must not inherit authorization from the new link.
        raise ValueError(HELD)
    if not commitment:
        if frappe.db.exists("OpenPractice Billing Case", {"claim_batch": batch.name, STAMP: ["is", "set"]}):
            frappe.throw(HELD)
        yield
        return
    with _locked() as changes:
        roster, rows = _bound_roster(batch.name, commitment)
        for row in rows:
            case = frappe.get_doc("OpenPractice Billing Case", row.name, for_update=True)
            case.check_permission("read")
            if case.docstatus != 1 or case.claim_batch != batch.name or case.get(STAMP) != row[STAMP]:
                raise RegistryAccessDenied()
            _, binding = _check(changes, case.as_dict(), roster=roster)
            if portal_reference:
                changes.store.mark_submitted(*binding, batch.name)
                receipt = Submission.recorded(batch.name, batch.file_sha256, batch.phi_snapshot_ref, portal_reference)
                changes.store.record_upload(binding[0], case.name, receipt)
        yield


def review(case, work_id=None, action=None):
    import frappe

    try:
        if "ehr_exchange" in frappe.conf:
            from .exchange_review import review as exchange_review

            return exchange_review(case, work_id, action)
        changes = _journal()
        link = _linked_patient(case.chart_encounter_ref)
        if (case.docstatus not in (0, 1) or not case.get(STAMP) or case.charge_source == "Manual"
                or link.practice_patient[2] != case.subscriber_ref):
            raise RegistryAccessDenied()
        binding = (case.name, case.get(STAMP), case.claim_batch, case.chart_encounter_ref)

        @contextmanager
        def verified():
            from .open_practice.doctype.openpractice_claim_batch.openpractice_claim_batch import case_submission

            yield case_submission(case)
            frappe.only_for("OpenPractice Test Biller")
            frappe.only_for("OpenPractice Billing Evidence")
            case.check_permission("read")
            if changes is not _journal():
                raise RegistryAccessDenied()

        if work_id is not None or action is not None:
            if case.docstatus != 1 or not case.claim_batch:
                raise RegistryAccessDenied()
            changes.decide(link.link_id, work_id, action, binding=binding, verify_upload=verified)
            return {"status": "recorded"}
        items = changes.work(link.link_id, binding=binding, verify_upload=verified)
        if items:
            return {k: items[0][k] for k in ("id", "kind", "reason", "actions", "decision")}
        return {"status": "none"}
    except (ApiFault, RegistryAccessDenied, ValueError):
        frappe.throw("This clinical review is unavailable.", frappe.PermissionError)


@contextmanager
def assigned_requests(receipt):
    """Resolve the cases on the server and disclose only the biller's own work."""
    import frappe

    if "ehr_exchange" in frappe.conf:
        from .exchange_review import assigned

        with assigned(receipt) as requests:
            yield requests
        return
    changes = _journal()
    with changes.follow_ups(receipt) as rows:
        for item in rows:
            case = frappe.get_doc("OpenPractice Billing Case", item["case"])
            case.check_permission("read")
            link = item.pop("link")
            if (case.docstatus != 1 or case.name != item["case"] or case.claim_batch != receipt.batch
                    or case.charge_source == "Manual" or case.get(STAMP) != item.pop("stamp")
                    or case.chart_encounter_ref != item.pop("encounter")
                    or _linked_patient(case.chart_encounter_ref) != link
                    or case.subscriber_ref != link.practice_patient[2]):
                raise RegistryAccessDenied()
        yield rows
        if changes is not _journal():
            raise RegistryAccessDenied()
