"""Isolated synthetic enrollment decision for the Registry Frappe 16 bench.

The application under test supplies booking, current claim preparation, batch
release, the frozen pair, downloads and acknowledgment correlation. The test
supplies a trusted approval and outstanding queue. Never import this module
from a request handler or use these examples as enrollment evidence.
"""

from base64 import b64encode
from datetime import date, datetime, timedelta
from decimal import Decimal
from hashlib import sha256
import json
from pathlib import Path
import sys
from unittest.mock import patch

import frappe

from claimlab.x837p import parse
from open_practice import billing
from open_practice.desk_billing import DESK_APPOINTMENT
from open_practice.open_practice.doctype.openpractice_claim_batch import openpractice_claim_batch as claims
from open_practice.site import registry_binding_fingerprint
from open_practice.tests.test_billing import SYNTHETIC_ROSTER_CSV, FLU_SETTINGS
from open_practice.tests.test_novitas_ack import response_277, response_999

from open_practice.participation_release import Approval, HeldCharge, Outcome, ParticipationKey, plan_release
from registry_bench_acceptance import (
    BOUND_SCOPE_FILE, HttpSession, REGISTRAR, RENDERER, api_ok, check_registry_tls,
    SYNTHETIC_ROSTER_MBI, SYNTHETIC_CORRECTED_MBI, check_colorado_subscribers,
    fixture_renderers_path, remove_novitas_fixture, synthetic_renderer_file, synthetic_renderer_rule,
    configure_novitas_fixture, read_password, require_disposable_site, require_tls_origin,
    seed_clinician, wait_for_billing_config, write_bench_site_config,
)


def rescrub(held, case, settings, roster):
    """Rebuild from the same sources as batch release. Compare the original terms."""
    if not case.coverage_verified or case.source_appointment != held.appointment:
        return False
    visit = frappe.get_doc(DESK_APPOINTMENT, held.appointment, for_update=True)
    key = held.key
    if (visit.registry_practice, visit.registry_office, visit.location, visit.registry_provider) != (
        key.practice, key.office, key.location, key.booked_clinician
    ):
        return False
    if visit.stage != "wrapped" or str(visit.day) != held.service_day.isoformat():
        return False
    if registry_binding_fingerprint(key.practice, visit.registry_patient) != case.registry_binding_sha256:
        return False
    try:
        row = case.as_dict()
        identity = claims.load_site_registry_identity(case.subscriber_ref, cases=[row], roster=roster)
        if not identity or (identity["practice_id"], identity["office_id"]) != (key.practice, key.office):
            return False
        data = billing.prepare_test_batch(
            settings, [row], control_number=claims._next_interchange_control(settings),
            now=claims.now_datetime(), roster=roster, registry_identities={case.subscriber_ref: identity},
        )
    except ValueError:
        return False
    entity = data["billing_provider"]
    claim = data["claims"][0]["claim"]
    payer = data["claims"][0]["payer"]
    return (
        (entity["npi"], entity["tax_qualifier"], entity["tax_id"]) ==
        (key.billing_npi, key.tax_qualifier, key.tax_id)
        and (payer["id"], payer["filing"], payer["name"]) == (key.payer, key.filing, key.product)
        and claim["rendering_provider"] == {"first": "TEST", "last": "CLINICIAN", "npi": key.rendering_npi}
        and claim["id"] == held.case_id and claim["pos"] == held.place_of_service
        and str(case.service_date) == held.service_day.isoformat()
        and sum(line["charge"] for line in claim["lines"]) * 100 == held.cents
    )


def release_once(approval, holds):
    require_disposable_site(frappe)
    assert frappe.session.user == REGISTRAR
    claims.lock_billing_practice()
    pending = {}
    for held in sorted(holds, key=lambda h: h.case_id):
        case = frappe.get_doc("OpenPractice Billing Case", held.case_id, for_update=True)
        case.check_permission("read")
        assert case.docstatus == 1
        if not case.claim_batch:
            pending[held.case_id] = case
    settings = frappe.db.get_singles_dict("OpenPractice EDI Settings", for_update=True)
    roster = claims.load_site_roster()
    assert roster.approval_reference == "LOCAL-IDENTITY-ACCEPTANCE"
    plan = plan_release(
        approval, (h for h in holds if h.case_id in pending),
        lambda h: rescrub(h, pending[h.case_id], settings, roster),
    )
    eligible = plan.cases(Outcome.ELIGIBLE)
    if not eligible:
        return plan, None
    batch = frappe.get_doc(
        doctype="OpenPractice Claim Batch",
        billing_cases=[{"billing_case": name} for name in eligible],
    ).insert()
    batch.submit()
    return plan, batch


def check_frozen(batch, plan, members):
    claims.download_837p(batch.name)
    payload = frappe.local.response["filecontent"]
    digest = sha256(payload).hexdigest()
    assert digest == batch.file_sha256 and batch.phi_snapshot_ref and not batch.portal_reference
    segments = parse(payload.decode("ascii"))
    assert segments[0][15] == "T" and sum(s[0] == "ST" for s in segments) == 1
    wanted = set(plan.cases(Outcome.ELIGIBLE))
    assert len(wanted) == batch.claim_count
    chosen = {case: members[case] for case in wanted}
    assert {member for _, member in chosen.values()} == {SYNTHETIC_ROSTER_MBI, SYNTHETIC_CORRECTED_MBI}
    check_colorado_subscribers(segments, chosen)
    assert [s[1] for s in segments if s[0] == "SV1"] == ["HC:G0008"] * len(wanted)
    assert [s[1] for s in segments if s[0] == "HI"] == ["ABK:Z23"] * len(wanted)
    renderers = {}
    current = None
    for segment in segments:
        if segment[0] == "CLM":
            assert current is None and segment[1] in wanted and segment[1] not in renderers
            current = segment[1]
            assert Decimal(segment[2]) == Decimal("25.00")
        elif segment[:2] == ["NM1", "82"]:
            assert current and segment[8] == "XX"
            renderers[current] = segment[9]
            current = None
    assert current is None and renderers == dict.fromkeys(wanted, plan.approval.key.rendering_npi)
    batch.portal_reference = "SYNTHETIC-LOCAL-RELEASE"
    batch.save()
    rejected = max(wanted)
    for report in (response_999(payload), response_277(payload, rejected={rejected}, summary_counts=True)):
        encoded = b64encode(report).decode("ascii")
        recorded = claims.record_novitas_acknowledgment(batch.name, encoded)
        assert claims.record_novitas_acknowledgment(batch.name, encoded) == recorded
    batch.reload()
    assert (batch.upload_file_sha256, batch.file_ack, batch.claim_ack) == (digest, "Accepted", "Rejected")
    assert frappe.db.count("OpenPractice Claim Acknowledgment", {
        "submission": batch.name, "outbound_sha256": digest, "portal_reference": batch.portal_reference,
    }) == 2
    outcomes = claims.claim_results(batch.name)["claims"]
    assert len(outcomes) == len(wanted)
    assert {x["case"]: x["status"] for x in outcomes} == {
        name: ("Rejected" if name == rejected else "Accepted") for name in wanted
    }
    return digest


def check_direct_submissions(cases, rule, config_path, roster_path):
    """An ordinary Desk submit must check the same participation without invoking the planner."""
    from open_practice.booked_renderers import HOLD

    require_disposable_site(frappe)
    file = fixture_renderers_path(roster_path)
    original_config = config_path.read_bytes()
    original_file = file.read_bytes()
    controls = []

    def exercise(label, selected, *, rules=None, raw=None, use_pin=True):
        frappe.db.savepoint("guard_test")
        try:
            if rules is not None or raw is not None:
                content = synthetic_renderer_file(rules) if raw is None else raw
                write_bench_site_config(file, content)
                if use_pin:
                    config = json.loads(original_config)
                    config["open_practice_novitas_renderers_sha256"] = sha256(content).hexdigest()
                    write_bench_site_config(config_path, json.dumps(config).encode())
            batch = frappe.get_doc(
                doctype="OpenPractice Claim Batch",
                billing_cases=[{"billing_case": name} for name in selected],
            ).insert()
            try:
                batch.submit()
            except frappe.ValidationError as error:
                assert str(error) == HOLD
                frappe.clear_messages()
            else:
                raise AssertionError("An unverified booking was released")
            assert not batch.phi_snapshot_ref and not batch.file_sha256 and not batch.interchange_control
            assert not frappe.db.exists("OpenPractice Claim PHI Snapshot", {"submission": batch.name})
            assert batch.reload().docstatus == 0 and not batch.frozen_billing
            assert not any(frappe.db.get_value("OpenPractice Billing Case", n, "claim_batch") for n in selected)
            controls.append(label)
        finally:
            frappe.db.rollback(save_point="guard_test")
            write_bench_site_config(file, original_file)
            write_bench_site_config(config_path, original_config)

    valid = [cases[6]]
    try:
        file.unlink()
        exercise("missing", valid)
        exercise("modified", valid, raw=original_file + b" ", use_pin=False)
        exercise("duplicate-field", valid, raw=b'{"synthetic":true,' + original_file[1:])
        exercise("non-synthetic", valid, raw=original_file.replace(b"true", b"false"))
        exercise("overlap", valid, rules=[rule, rule])
        exercise("before", [cases[0]])
        exercise("after", [cases[2]])
        exercise("other-provider", [cases[1]])
        exercise("mixed", [cases[6], cases[1]])
        exercise("mixed-reverse", [cases[1], cases[6]])
        for field, value in (
            ("practice_id", "another-practice"), ("office_id", "another-office"),
            ("location_id", "another-alf"), ("provider_id", "another-provider"),
            ("payer_product", "MEDICARE PART D"), ("payer_id", "00001"),
            ("payer_filing", "MC"), ("billing_npi", "9000000049"),
            ("billing_tax_qualifier", "SY"), ("billing_tax_id", "987654321"),
            ("rendering_npi", "9000000049"), ("rendering_last_name", "OTHER"),
            ("rendering_first_name", "OTHER"), ("rendering_taxonomy", "123456789X"),
        ):
            exercise(field, valid, rules=[dict(rule, **{field: value})])
    finally:
        write_bench_site_config(file, original_file)
        write_bench_site_config(config_path, original_config)
    assert len(controls) == len(set(controls)) == 24
    print("PASS: 24 direct submissions held before freeze, with no snapshot, control or case link")
    return controls


def check_provider_mix(base_url, site, sites_path, password):
    scope = json.loads(BOUND_SCOPE_FILE.read_text(encoding="utf-8"))
    A, B = RENDERER, "synthetic-second-booked"
    approved = {A: "9000000023", B: "9000000049"}
    assert FLU_SETTINGS["rendering_npi"] == approved[A] and FLU_SETTINGS["provider_name"] == "MEDS RX INC"
    frappe.init(site=site, sites_path=str(Path(sites_path).resolve()))
    frappe.connect()
    try:
        require_disposable_site(frappe)
        frappe.set_user("Administrator")
        seed_clinician(frappe, scope["practice_id"], B)
        frappe.get_doc("User", REGISTRAR).add_roles("OpenPractice Test Biller", "OpenPractice Billing Evidence")
        frappe.db.commit()
        print("PASS: Scoped two clinicians in the same practice and initialized the Meds Rx fixture.")
        biller = HttpSession(base_url, site)
        biller.login(REGISTRAR, password)
        subscribers = {}
        member_by_patient = {}
        roster_rows = [SYNTHETIC_ROSTER_CSV.splitlines()[0]]
        for index, suffix in enumerate("ABCDEFGHIJKLMNOPQRSTUVWXY", start=1):
            ref = f"BILLING-TEST-{index:06d}"
            family = f"VAXTEST{suffix}"
            identity = {
                "practice_id": scope["practice_id"], "legal_name": {"given": ["SYNTHETIC"], "family": family},
                "birth_date": "1950-01-01",
            }
            match = api_ok(biller, "search_candidates", identity)
            patient = api_ok(biller, "register_patient", {
                **scope, **identity, "match_check": match["match_check"], "registration_mode": "new_party",
                "administrative_sex": "female",
            }, key=f"synthetic-colorado-batch-patient-{index}")
            subscribers[ref] = patient["patient_id"]
            # Vary the example independently of the alternating clinician assignment.
            member = SYNTHETIC_ROSTER_MBI if index % 4 in (1, 2) else SYNTHETIC_CORRECTED_MBI
            member_by_patient[patient["patient_id"]] = (family, member)
            roster_rows.append(f"{ref},SYNTHETIC,{family},1950-01-01,F,25 QA AVENUE,DENVER,CO,80201,{member}")

        rule = synthetic_renderer_rule(scope["practice_id"], scope["office_id"], A,
                                       first_day="2026-11-24", last_day="2026-11-25")
        config, config_path, original, roster_path = configure_novitas_fixture(
            frappe, scope["practice_id"], subscribers, roster_csv="\n".join(roster_rows) + "\n", renderer_rules=[rule],
        )
        try:
            with patch.dict(frappe.conf, config):
                settings = frappe.get_single("OpenPractice EDI Settings")
                settings.update({**FLU_SETTINGS, "first_interchange_control": 730_001, "last_interchange_control": None})
                settings.save()
                frappe.db.commit()
            wait_for_billing_config()
            cases = []
            assignments = {}
            appts = {}
            days = {}
            day = "2026-11-24"
            start = datetime.fromisoformat(day+"T08:00")
            for idx, patient in enumerate(subscribers.values()):
                provider = B if idx % 2 else A
                day = {0: "2026-11-23", 2: "2026-11-26"}.get(idx, f"2026-11-{24 + (idx // 2) % 2}")
                slot = (start + timedelta(minutes=15*idx)).strftime("%H:%M")
                visit = api_ok(biller, "book_session", {
                    **scope, "provider_id":provider, "patient_id":patient, "location_id":"alf-bound-fixture",
                    "mode":"in-person", "day":day, "time":slot,
                })
                assert visit["provider_id"] == provider
                selection = {**scope, "appointment_id":visit["appointment_id"]}
                for stage in ("scheduled","available","ready","started","ended"):
                    request = {**selection,"stage":stage}
                    if stage == "ended":
                        request["chart_complete"] = True
                    current = api_ok(biller, "advance_session", request)
                    assert current["provider_id"] == provider
                assert current["stage"] == "wrapped"
                name = api_ok(biller, "prepare_mock_billing", selection)["billing_case_id"]
                assignments[name] = provider
                days[name] = day
                appts[name] = (visit["appointment_id"], patient)
                cases.append(name)
            assert len(set(cases)) == 25
            print("PASS: Registered and wrapped 25 alternating clinician visits, each with a billing draft.")
            frappe.db.rollback()
            with patch.dict(frappe.conf, config):
                frappe.set_user(REGISTRAR)
                for name in cases:
                    case = frappe.get_doc("OpenPractice Billing Case", name)
                    row = frappe.get_doc(DESK_APPOINTMENT, case.source_appointment)
                    assert (case.source_appointment,row.registry_patient) == appts[name]
                    assert str(case.service_date) == str(row.day) == days[name]
                    assert row.registry_provider == assignments[name] and row.location == "alf-bound-fixture"
                    assert row.registry_practice == scope["practice_id"] and row.registry_office == scope["office_id"]
                    case.place_of_service = "60"
                    case.coverage_verified = 1
                    case.save().submit()
                frappe.db.commit()
                def counts():
                    return [frappe.db.count("OpenPractice Claim Batch"), frappe.db.count("OpenPractice Claim PHI Snapshot"),
                            frappe.db.count("OpenPractice Reconstruction Event")]
                initial = counts()
                direct = check_direct_submissions(cases, rule, config_path, roster_path)
                assert counts() == initial
                assert claims._next_interchange_control(
                    frappe.db.get_singles_dict("OpenPractice EDI Settings", for_update=True)
                ) == 730001
                # Immutable fixture inputs. The site EDI settings are checked against
                # these records and never used to construct them.
                def key_for(provider):
                    return ParticipationKey(
                        scope["practice_id"], scope["office_id"], "alf-bound-fixture",
                        provider, "9000000015", "EI", "123456789", "04112", "MB",
                        "MEDICARE PART B", approved[provider],
                    )

                holds = [
                    HeldCharge(n, key_for(assignments[n]), appts[n][0], date.fromisoformat(days[n]), "60", 2500)
                    for n in cases
                ]
                approval = Approval(key_for(A), "SYNTHETIC-A-RETRO", date(2026, 11, 24), date(2026, 11, 25))
                expected = {x for x in cases[6:] if assignments[x] == A}
                assert len(expected) == 10

                # A changed billing entity must not consume an interchange.
                frappe.db.savepoint("entity")
                frappe.set_user("Administrator")
                changed = frappe.get_single("OpenPractice EDI Settings")
                changed.tax_id = "987654321"
                changed.save()
                frappe.set_user(REGISTRAR)
                stopped, batch = release_once(approval, holds)
                assert batch is None and counts() == initial
                assert len(stopped.cases(Outcome.RECHECK_FAILED)) == 11
                frappe.db.rollback(save_point="entity")
                print("PASS: Changed tax ID held all 11 in-window claims without a snapshot or interchange")

                # Fault injection in this disposable test only. Leave one approved
                # charge in the queue whose coverage is no longer verified.
                frappe.db.set_value("OpenPractice Billing Case", cases[4], "coverage_verified", 0)
                plan, batch = release_once(approval, holds)
                assert plan.cases(Outcome.BEFORE_EFFECTIVE) == (cases[0],)
                assert plan.cases(Outcome.AFTER_TERM) == (cases[2],)
                assert plan.cases(Outcome.RECHECK_FAILED) == (cases[4],)
                assert set(plan.cases(Outcome.OTHER_PARTICIPATION)) == set(cases[1::2])
                assert plan.needs_disposition and plan.approval == approval
                assert set(plan.cases(Outcome.ELIGIBLE)) == expected
                assert sum(plan.cents(o) for o in Outcome) == 62500
                assert batch.interchange_control == "000730001" and batch.claim_count == 10
                assert counts()[:2] == [initial[0] + 1, initial[1] + 1]
                print("PASS: One approval released ten matching claims and accounted for all fifteen held charges")
                members = {name: member_by_patient[appts[name][1]] for name in cases}
                digest = check_frozen(batch, plan, members)
                print("PASS: Ten booked renderers matched the frozen file and two synthetic reports correlated")
                frappe.db.commit()

                # Re-open the committed state, then replay the approval in a different order.
                retry, new_batch = release_once(approval, holds[::-1])
                assert new_batch is None and len(retry.decisions) == 15
                assert retry.decisions == tuple(pair for pair in plan.decisions if pair[1] != Outcome.ELIGIBLE)
                linked = frappe.get_all(
                    "OpenPractice Billing Case", filters={"name": ["in", cases]}, fields=["name", "claim_batch"],
                )
                assert len(linked) == len(cases)
                assert all(row.claim_batch == batch.name if row.name in expected else not row.claim_batch
                           for row in linked)
                assert counts()[:2] == [initial[0] + 1, initial[1] + 1]
                assert claims._next_interchange_control(
                    frappe.db.get_singles_dict("OpenPractice EDI Settings", for_update=True)
                ) == 730002
                # Current participation must never be used to reconstruct the frozen record.
                write_bench_site_config(fixture_renderers_path(roster_path), b"{}")
                claims.download_837p(batch.name)
                assert sha256(frappe.local.response["filecontent"]).hexdigest() == digest
                print("PASS: Committed retry preserved the frozen file and 15 holds without a second submission")
                print("PARTICIPATION_RESULT " + json.dumps({
                    "direct_holds": direct, "history_without_current_rule": True,
                    "cases": len(cases), "outcomes": {o.value: len(plan.cases(o)) for o in Outcome},
                    "cents": {o.value: plan.cents(o) for o in Outcome}, "sha256": digest,
                    "renderer_matches": len(expected), "other_tax_id_held": 11,
                    "retry_outstanding": len(retry.decisions), "effective": approval.effective.isoformat(),
                    "through": approval.through.isoformat(), "file_ack": batch.file_ack,
                    "accepted": len(expected) - 1, "rejected": 1, "synthetic": True, "uploaded": False,
                }, sort_keys=True))
        finally:
            write_bench_site_config(config_path, original)
            remove_novitas_fixture(roster_path)
    finally:
        frappe.destroy()


if __name__ == "__main__":
    if not __debug__ or len(sys.argv) != 4 or sys.argv[2] != "registry.localhost":
        raise SystemExit("Use the isolated registry test runner.")
    check_registry_tls(require_tls_origin(sys.argv[1]))
    check_provider_mix(*sys.argv[1:], read_password())
