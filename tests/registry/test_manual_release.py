"""Synthetic Frappe document lifecycle, with real case, batch and reconstruction controllers."""

from contextlib import closing
from copy import deepcopy
from hashlib import sha256
from importlib import import_module
import json
from pathlib import Path
import sqlite3
import sys
from types import SimpleNamespace
from unittest import TestCase, skipUnless
from unittest.mock import Mock, patch

import open_practice
from open_practice import registry
from open_practice.tests.test_billing import FLU_SETTINGS, NOW
from test_manual_charge import ACTOR, REF, SCHEMA, UNLINKED, manual_case


class Document(dict):
    __getattr__ = dict.get
    __setattr__ = dict.__setitem__
    set = dict.__setitem__

    def as_dict(self):
        return dict(self)

    def get_doc_before_save(self):
        return self.previous

    def is_new(self):
        return self.previous is None

    def check_permission(self, action):
        if action != "read":
            raise PermissionError


def fail(reason, error=ValueError):
    raise error(reason)


class ManualReleaseTests(TestCase):
    def setUp(self):
        self.roles = {"OpenPractice Test Biller", "OpenPractice Billing Evidence"}
        self.site = SimpleNamespace(
            conf=dict(UNLINKED), flags=SimpleNamespace(), local=SimpleNamespace(response={}),
            PermissionError=PermissionError, session=SimpleNamespace(user=ACTOR),
            whitelist=lambda **kwargs: lambda fn: fn, get_roles=lambda *args: self.roles, throw=fail,
            only_for=lambda role: None if role in self.roles else fail("denied", PermissionError),
            db=Mock(), get_doc=self.get_doc, get_all=self.get_all,
        )
        self.site.db.get_singles_dict.return_value = {**FLU_SETTINGS, "first_interchange_control": 17}
        self.site.db.get_values.return_value = []
        self.site.db.exists.return_value = False
        self.site.db.get_value.side_effect = lambda *args, **kwargs: self.snapshot
        self.site.db.set_value.side_effect = self.link
        self.enterContext(patch.dict(vars(open_practice)))
        self.enterContext(patch.dict(vars(registry)))
        self.enterContext(patch.dict(sys.modules, {
            "frappe": self.site, "frappe.model.document": SimpleNamespace(Document=Document),
            "frappe.utils": SimpleNamespace(getdate=NOW.date, now_datetime=lambda: NOW),
        }))
        prefix = "open_practice.open_practice.doctype."
        for name in ("open_practice.site", "open_practice.desk_billing",
                     prefix + "openpractice_billing_case.openpractice_billing_case",
                     prefix + "openpractice_claim_batch.openpractice_claim_batch"):
            sys.modules.pop(name, None)
        self.cases = import_module(prefix + "openpractice_billing_case.openpractice_billing_case")
        self.batches = import_module(prefix + "openpractice_claim_batch.openpractice_claim_batch")
        self.case = self.cases.OpenPracticeBillingCase(**manual_case(), flags={}, docstatus=0)
        self.batch = self.batches.OpenPracticeClaimBatch(
            name="BATCH-SYNTHETIC-17", docstatus=1, billing_cases=[Document(billing_case=self.case.name)],
            flags=SimpleNamespace(),
        )
        self.snapshot = None
        self.events = []

    def get_doc(self, kind=None, name=None, **values):
        if kind == "OpenPractice Billing Case":
            self.assertEqual(name, self.case.name)
            return self.case
        if kind == "OpenPractice Claim Batch":
            self.assertEqual(name, self.batch.name)
            return self.batch
        if kind == "OpenPractice Claim PHI Snapshot":
            self.assertEqual(name, self.snapshot.name)
            return self.snapshot

        def insert(*, ignore_permissions):
            self.assertTrue(ignore_permissions)
            if values["doctype"] == "OpenPractice Claim PHI Snapshot":
                self.assertIsNone(self.snapshot)
                self.snapshot = Document(**values, name="opaque-id")
                return self.snapshot
            self.assertEqual(values["doctype"], "OpenPractice Reconstruction Event")
            self.events.append(values)

        return SimpleNamespace(insert=insert)

    def link(self, kind, name, field, value):
        self.assertEqual((kind, name, field), ("OpenPractice Billing Case", self.case.name, "claim_batch"))
        self.case.claim_batch = value

    def get_all(self, kind, *, filters, fields):
        self.assertEqual(kind, "OpenPractice Billing Case")
        self.assertEqual(filters["claim_batch"], self.case.claim_batch)
        if filters.get("charge_source") == "Manual":
            if self.case.charge_source != "Manual":
                return []
            return [Document({k: self.case[k] for k in fields})]
        if "chart_revision" in fields:
            return [Document({k: self.case.get(k) for k in fields})]
        self.assertIn("registry_coverage_sha256", filters)
        return []

    def draft(self):
        self.case.validate()
        self.case.previous = Document(deepcopy(dict(self.case)))

    def submit(self):
        self.case.docstatus = 1
        self.case.validate()
        self.case.before_submit()

    def release(self):
        self.batch.validate()
        self.batch.before_submit()
        self.batch.on_submit()

    def download(self):
        self.site.local.response.clear()
        self.batches.download_837p(self.batch.name)
        return self.site.local.response["filecontent"]

    def use_exchange(self):
        from open_practice.charting import BillingFacts

        self.site.conf = {"open_practice_novitas_test": 1, "ehr_exchange": {}}
        self.site.local.site = "practice.localhost"
        self.reader = Mock(return_value=BillingFacts(
            "BILLING-TEST-000001", NOW.date(), ("Z23",), "f" * 64,
        ))
        self.peer = SimpleNamespace(read_facts=self.reader, require_current=Mock(),
                                    comparison_facts=Mock(return_value=self.reader.return_value))
        self.enterContext(patch.dict(sys.modules, {"open_practice.ehr_site": self.peer}))
        self.case = self.cases.OpenPracticeBillingCase(
            name=self.case.name, flags={}, docstatus=0, chart_encounter_ref="authorized-visit",
            coverage_verified=1, charges=[{"procedure_code": "99213", "charge": 25,
                                           "units": 1, "diagnosis_pointers": "1"}],
        )

    def test_exchange_controls_draft_approval_release_and_replay(self):
        self.use_exchange()
        self.site.conf.update(open_practice_mock_clinical_review=1, open_practice_mock_clinical_facts={})
        self.draft()
        self.assertEqual(self.case.chart_revision, "f" * 64)
        self.assertIsNone(self.case.clinical_review_sha256)
        self.submit()
        self.reader.side_effect = ValueError("exchange offline")
        with self.assertRaisesRegex(ValueError, "exchange offline"):
            self.release()
        self.assertIsNone(self.snapshot)
        self.assertIsNone(self.case.claim_batch)
        self.reader.side_effect = None
        self.release()
        self.assertEqual([c.args for c in self.reader.call_args_list], [("authorized-visit",)] * 4)
        self.reader.side_effect = AssertionError("reconstruction must not read a live chart")
        original = self.download()
        self.assertEqual(sha256(original).hexdigest(), self.batch.file_sha256)
        self.batch.update(portal_reference="simulated-only", upload_file_sha256=self.batch.file_sha256)
        self.assertEqual(original, self.download())
        self.assertEqual(len(self.events), 2)
        self.reader.side_effect = None
        with patch.object(self.batches, "compare_mock_diagnoses", side_effect=AssertionError("mock comparison")):
            compare = self.batches.compare_submitted_diagnoses
            self.assertEqual(compare(self.case.name), {"submitted": ["Z23"], "status": "unchanged", "current": ["Z23"]})
            from dataclasses import replace
            facts = self.reader.return_value
            self.peer.comparison_facts.return_value = replace(facts, diagnoses=("E119",))
            self.assertEqual(compare(self.case.name), {"submitted": ["Z23"], "status": "changed", "current": ["E11.9"]})
            self.peer.comparison_facts.return_value = replace(facts, subscriber_ref="wrong")
            self.assertEqual(compare(self.case.name)["status"], "unavailable")
            self.peer.comparison_facts.return_value = None
            self.assertEqual(compare(self.case.name)["status"], "no_billable_facts")
            self.peer.comparison_facts.side_effect = ValueError("unknown revision")
            self.reader.side_effect = AssertionError("unverified revision")
            self.assertEqual(compare(self.case.name), {"submitted": ["Z23"], "status": "unavailable", "current": []})

    def test_disabled_exchange_cannot_use_a_valid_mock_visit_or_manual_entry(self):
        self.site.local.site = "practice.localhost"
        self.site.conf["ehr_exchange"] = None
        with self.assertRaises(ValueError):
            self.draft()
        self.use_exchange()
        self.case.chart_encounter_ref = REF
        self.reader.side_effect = ValueError("exchange disabled")
        with self.assertRaisesRegex(ValueError, "exchange disabled"):
            self.draft()
        self.reader.assert_called_once_with(REF)
        self.assertIsNone(self.case.chart_revision)

    def test_exchange_withdrawal_blocks_unsent_file_but_keeps_transmitted_history(self):
        self.use_exchange()
        self.draft()
        self.submit()
        self.release()
        self.assertEqual(self.snapshot.exchange_review_sha256,
                         json.loads(self.batch.frozen_billing)["exchange_review_sha256"])
        self.assertEqual(len(self.snapshot.exchange_review_sha256), 64)
        initial = self.download()
        self.peer.require_current.side_effect = ValueError("hold for review")
        with self.assertRaises(ValueError):
            self.download()
        self.batch.previous = Document(deepcopy(dict(self.batch)))
        self.batch.portal_reference = "simulated-only"
        with patch.object(self.batches, "_recorded_acknowledgments", return_value={}):
            with self.assertRaises(ValueError):
                self.batch.before_update_after_submit()
            self.assertIsNone(self.batch.upload_file_sha256)
            self.peer.require_current.side_effect = None
            self.batch.before_update_after_submit()
        self.assertEqual(self.batch.upload_file_sha256, self.batch.file_sha256)
        self.peer.require_current.side_effect = AssertionError("must use only the frozen pair")
        self.site.conf.pop("ehr_exchange")
        self.assertEqual(initial, self.download())
        self.assertEqual(len(self.events), 2)

    def test_untransmitted_exchange_case_requires_its_original_evidence_and_site(self):
        self.use_exchange()
        self.draft()
        self.submit()
        self.release()
        original = self.batch.frozen_billing
        with patch.dict(self.case, chart_revision="b" * 64), self.assertRaises(ValueError):
            self.download()
        with patch.dict(self.snapshot, exchange_review_sha256=None), self.assertRaises(ValueError):
            self.download()
        self.site.conf.pop("ehr_exchange")
        with self.assertRaises(ValueError):
            self.download()
        self.assertEqual(self.batch.frozen_billing, original)
        self.assertEqual(self.events, [])

    def test_unbooked_exchange_draft_uses_only_its_bound_registry_office(self):
        self.use_exchange()
        self.site.conf.update(
            open_practice_novitas_registry={"practice_id": "clinic", "subscribers": {"BILLING-TEST-000001": "pat"}},
            open_practice_practicelab=1, open_practice_novitas_roster_mode="approved-synthetic",
        )
        desk = import_module("open_practice.desk_billing")
        configuration = import_module("open_practice.site")
        link = ("clinic", "pat", Document(office="assigned"), None)
        with patch.object(configuration, "_registry_link", return_value=link) as lookup:
            self.draft()
            lookup.assert_called_with(self.case.subscriber_ref, (self.case.service_date,))
        self.assertEqual(self.case.registry_binding_sha256, desk.registry_binding_fingerprint("clinic", "pat"))
        self.site.db.get_value.side_effect = None
        self.site.db.get_value.return_value = "assigned"
        self.site.db.escape.side_effect = lambda value: "'" + value + "'"
        self.site.get_all = Mock(return_value=["assigned", "different"])
        roles = {ACTOR: "assigned", "other@example.invalid": "different"}
        with patch.object(desk, "_can_read_billing_office", side_effect=lambda user, practice, office: roles[user] == office):
            self.assertIsNone(desk.registry_case_has_permission(self.case, ACTOR, "read"))
            self.assertIs(desk.registry_case_has_permission(self.case, "other@example.invalid", "read"), False)
            for user, office in roles.items():
                clause = desk.registry_case_permission_query(user)
                self.assertIn("role_row.office IN ('" + office + "')", clause)
                self.assertIn(self.case.registry_binding_sha256, clause)
        with patch.object(configuration, "_registry_link", return_value=None), self.assertRaises(ValueError):
            self.draft()

    def test_exchange_failed_final_witness_preserves_only_the_reconstruction_audit(self):
        self.use_exchange()
        self.draft()
        self.submit()
        self.release()
        self.batch.update(portal_reference="simulated-only", upload_file_sha256=self.batch.file_sha256)
        sys.modules.pop("open_practice.ehr_site", None)
        exchange = import_module("open_practice.ehr_site")
        gate = Mock()
        gate.current.side_effect = ValueError("stale_witness")
        peer = SimpleNamespace(scope="bound")
        self.site.db.sql.return_value = [(1,)]
        with closing(sqlite3.connect(":memory:")) as db, \
                patch.object(exchange, "_billing_peer", return_value=({}, "link", gate, peer)), \
                patch.object(exchange, "_transmitted", side_effect=AssertionError("batch relock")), \
                patch.object(exchange, "Receiver") as receiver:
            db.execute("CREATE TABLE evidence (kind TEXT)")
            self.site.db.savepoint.side_effect = lambda key: db.execute("SAVEPOINT " + key)
            self.site.db.rollback.side_effect = lambda save_point: db.execute("ROLLBACK TO " + save_point)
            insert = self.site.get_doc

            def audit(*args, **kw):
                if kw.get("doctype") == "OpenPractice Reconstruction Event":
                    db.execute("INSERT INTO evidence VALUES ('reconstruction')")
                return insert(*args, **kw)

            self.site.get_doc = audit
            receiver.return_value.read.side_effect = lambda *_: db.execute("INSERT INTO evidence VALUES ('tentative')")
            result = self.batches.compare_submitted_diagnoses(self.case.name)
            self.assertEqual(result, {"submitted": ["Z23"], "current": [], "status": "unavailable"})
            self.assertEqual(db.execute("SELECT kind FROM evidence").fetchall(), [("reconstruction",)])
            self.site.db.rollback.assert_called_once()
            gate.current.assert_called_once()
            receiver.return_value.review_action.return_value = "hold_for_review"
            with self.assertRaisesRegex(ValueError, "hold_for_review"):
                exchange.require_current(self.case.chart_encounter_ref, self.case.chart_revision)

    def test_linked_subscriber_must_have_the_same_unique_desk_mapping_before_chart_access(self):
        self.use_exchange()
        sys.modules.pop("open_practice.ehr_site", None)
        exchange = import_module("open_practice.ehr_site")
        self.site.conf.update(
            open_practice_novitas_registry={"practice_id": "clinic", "subscribers": {"member": "patient"}},
            open_practice_novitas_roster_mode="approved-synthetic",
        )
        cfg = {"links": {"entry": {"subscriber": "member", "encounters": ["visit"]}}}
        with patch.object(exchange, "config", return_value=cfg), patch.object(exchange, "require"), \
                patch.object(exchange, "locked", side_effect=AssertionError("peer access")):
            with self.assertRaisesRegex(ValueError, "unique"):
                exchange.read_facts("visit")
            self.site.conf["open_practice_practicelab"] = 1
            self.site.conf["open_practice_novitas_registry"]["subscribers"]["other"] = "patient"
            with self.assertRaisesRegex(ValueError, "unique"):
                exchange.read_facts("visit")
        self.site.db.get_value.assert_not_called()

    def test_status_without_a_case_requires_current_subscriber_access(self):
        self.use_exchange()
        sys.modules.pop("open_practice.ehr_site", None)
        exchange = import_module("open_practice.ehr_site")
        cfg = {"links": {"entry": {"subscriber": "member", "encounters": ["visit"]}}}
        with patch.object(exchange, "config", return_value=cfg), patch.object(exchange, "require"), \
                patch.object(exchange, "_transmitted", return_value=False), \
                patch.object(exchange, "locked", side_effect=AssertionError("peer access")), \
                patch("open_practice.site._registry_link", side_effect=PermissionError) as check:
            with self.assertRaises(PermissionError):
                exchange.review_status("visit", "prior")
        check.assert_called_once_with("member", ())

    def test_standalone_review_takes_billing_locks_before_exchange_control(self):
        self.site.conf["ehr_exchange"] = {}
        sys.modules.pop("open_practice.ehr_site", None)
        exchange = import_module("open_practice.ehr_site")
        order = []
        cfg = {"links": {"entry": {"subscriber": "member", "encounters": ["visit"]}}}
        gate = Mock()
        with patch.object(exchange, "config", return_value=cfg), patch.object(exchange, "require"), \
                patch.object(exchange, "_transmitted", side_effect=lambda *_: order.append("billing") or True), \
                patch.object(exchange, "locked", side_effect=lambda _: order.append("exchange") or gate), \
                patch.object(exchange, "channel"), patch.object(exchange, "_require_evidence"), \
                patch.object(exchange, "Receiver") as receiver:
            exchange.review_status("visit", "revision")
        self.assertEqual(order, ["billing", "exchange"])
        receiver.return_value.review_action.assert_called_once_with("revision", submitted=True)
        gate.current.assert_called_once()

    def test_previously_tracked_case_cannot_lose_its_review_on_cutover(self):
        self.use_exchange()
        self.case.previous = Document(clinical_review_sha256="c" * 64)
        with self.assertRaisesRegex(ValueError, "clinical review"):
            self.draft()
        self.reader.assert_not_called()

    def test_unlinked_draft_approval_release_and_audited_read_after_patient_and_exporter_change(self):
        self.case.update(manual_actor="forged", manual_reason="forged", manual_digest="forged", manual_at="forged")
        with patch("open_practice.billing.read_mock_billing_facts", side_effect=AssertionError("chart lookup")):
            self.draft()
            self.assertEqual(self.case.manual_actor, ACTOR)
            self.assertEqual(self.case.manual_reason, "no_linked_ehr")
            self.assertIsNone(self.case.chart_revision)
            self.site.session.user = "reviewer@example.invalid"
            self.case.update(manual_actor="overwritten", manual_at="forged")
            self.submit()
            self.release()
        self.assertEqual(self.batch.phi_snapshot_ref, self.snapshot.name)
        private = json.loads(self.snapshot.manual_provenance)[self.case.name]
        self.assertEqual(private, {
            "source": "manual", "actor": ACTOR, "entered_at": self.case.previous.manual_at,
            "visit": self.case.manual_visit_ref, "reason": "no_linked_ehr", "entry_sha256": self.case.manual_digest,
        })
        for secret in (ACTOR, self.case.name, self.case.manual_visit_ref, self.case.subscriber_ref, "Z23", "G0008"):
            self.assertNotIn(secret, self.batch.frozen_billing)
        initial = self.download()
        self.assertEqual(sha256(initial).hexdigest(), self.batch.file_sha256)
        self.assertIn(b"HI*ABK:Z23", initial)
        self.assertIn(b"SV1*HC:G0008", initial)
        with patch("open_practice.billing.get_test_subscriber", side_effect=AssertionError("changed patient")), \
                patch("claimlab.x837p.build_segments", side_effect=AssertionError("new exporter")):
            self.assertEqual(initial, self.download())
        self.assertEqual([item["file_sha256"] for item in self.events], [self.batch.file_sha256] * 2)
        with self.assertRaisesRegex(ValueError, "no comparable"):
            self.batches.compare_submitted_diagnoses(self.case.name)
        self.roles.remove("OpenPractice Billing Evidence")
        with self.assertRaises(PermissionError):
            self.download()
        self.assertEqual(len(self.events), 2)

    def test_only_a_named_biller_may_enter_or_approve(self):
        for user in ("Administrator", "Guest", ""):
            self.site.session.user = user
            with self.assertRaises(PermissionError):
                self.draft()
        self.site.session.user = ACTOR
        self.draft()
        self.roles.clear()
        with self.assertRaises(PermissionError):
            self.submit()

    def test_manual_draft_cannot_switch_sources_or_change_visit_at_submission(self):
        self.draft()
        for field, changed in (("subscriber_ref", "BILLING-TEST-000002"), ("manual_diagnoses", "I10"),
                               ("service_date", "2026-11-19"), ("manual_visit_ref", "SB-0002"),
                               ("charge_source", "Chart"), ("manual_final", 0), ("coverage_verified", 0)):
            with patch.dict(self.case, {field: changed}), self.subTest(field=field), self.assertRaises(ValueError):
                self.submit()
        self.assertIsNone(self.snapshot)

    def test_must_save_before_approval_and_recheck_entry_at_release(self):
        with self.assertRaises(ValueError):
            self.submit()
        self.case.docstatus = 0
        self.draft()
        self.submit()
        self.case.charges[0]["charge"] = 17
        with self.assertRaisesRegex(ValueError, "approval"):
            self.release()
        self.assertIsNone(self.snapshot)

    def test_regular_case_cannot_attach_untrusted_manual_provenance(self):
        self.site.conf.pop("open_practice_manual_charge_entry")
        self.case.update(charge_source="Chart", chart_encounter_ref=REF)
        with self.assertRaisesRegex(ValueError, "cannot carry"):
            self.draft()

    def test_direct_manual_creation_cannot_bypass_registry_session_scope(self):
        self.site.conf["open_practice_novitas_registry"] = {"practice_id": "clinic"}
        with self.assertRaisesRegex(ValueError, "wrapped registry session"):
            self.draft()
        self.case.source_appointment = "visit-" + "a" * 64
        with self.assertRaises(PermissionError):
            self.draft()

    def test_reconstruction_rejects_ambiguous_json_and_changed_office_scope(self):
        self.draft()
        self.submit()
        self.release()
        original = self.batch.frozen_billing
        billing = json.loads(original)
        for reason, raw in (
            ("duplicate", '{"segments":["SYNTHETIC"],' + original[1:]),
            ("escaped duplicate", r'{"\u0073egments":[],' + original[1:]),
            ("shape", json.dumps({**billing, "registry_scope": {"patient": "SYNTHETIC"}})),
            ("changed", json.dumps({**billing, "registry_scope": [["other", "office"]]})),
            ("null", json.dumps({**billing, "registry_scope": None})),
        ):
            with self.subTest(case=reason), patch.dict(self.batch, frozen_billing=raw):
                with self.assertRaisesRegex(ValueError, "could not be reconstructed"):
                    self.batches._read_frozen_pair(self.batch)
        phi = self.snapshot.frozen_phi
        first = next(iter(json.loads(phi)))
        duplicate = "{" + json.dumps(first) + ":null," + phi[1:]
        with patch.dict(self.snapshot, frozen_phi=duplicate):
            with self.assertRaisesRegex(ValueError, "could not be reconstructed"):
                self.download()
        self.assertEqual(self.events, [])

    def test_legacy_scope_requires_original_case_evidence_matching_the_seal(self):
        self.draft()
        self.submit()
        self.release()
        original = self.batches._read_frozen_pair(self.batch)
        billing = json.loads(self.batch.frozen_billing)
        del billing["registry_scope"]
        self.batch.frozen_billing = json.dumps(billing)
        self.snapshot.registry_scope_sha256 = self.batches._scope_digest([["clinic", "west"]])
        booking = Document(registry_practice="clinic", registry_office="west", registry_patient="patient")
        case = Document(source_appointment="visit", registry_binding_sha256=None)
        cases = {self.batch.name: [case]}
        with patch.object(self.batches, "_legacy_scope_rows") as lookup:
            lookup.return_value = cases, {"visit": booking}, {}
            self.assertEqual(self.batches._read_frozen_pair(self.batch), original)
            lookup.assert_called_once_with([self.batch.name])
            incomplete = Document(registry_practice="clinic")
            for missing in (({}, {}, {}), (cases, {}, {}), (cases, {"visit": incomplete}, {})):
                lookup.return_value = missing
                with self.assertRaisesRegex(ValueError, "could not be reconstructed"):
                    self.batches._read_frozen_pair(self.batch)
            lookup.return_value = cases, {"visit": booking}, {}
            booking.registry_office = "east"
            with self.assertRaisesRegex(ValueError, "could not be reconstructed"):
                self.batches._read_frozen_pair(self.batch)
            case.update(source_appointment=None, registry_binding_sha256="original-binding")
            lookup.return_value = cases, {}, {"original-binding": ("clinic", "west")}
            self.assertEqual(self.batches._read_frozen_pair(self.batch), original)
            lookup.return_value = cases, {}, {"another-binding": ("clinic", "west")}
            with self.assertRaisesRegex(ValueError, "could not be reconstructed"):
                self.batches._read_frozen_pair(self.batch)
            self.batch.frozen_billing = json.dumps({**billing, "registry_scope": [["clinic", "west"]]})
            lookup.reset_mock()
            self.assertEqual(self.batches._read_frozen_pair(self.batch), original)
            lookup.assert_not_called()
        self.assertEqual(self.events, [])

    def test_legacy_download_reuses_one_lookup_and_rechecks_snapshot_seal(self):
        self.draft()
        self.submit()
        self.release()
        billing = json.loads(self.batch.frozen_billing)
        del billing["registry_scope"]
        self.batch.frozen_billing = json.dumps(billing)
        original = self.batches._scope_digest([["clinic", "west"]])
        self.snapshot.registry_scope_sha256 = original
        case = Document(registry_binding_sha256="binding")
        rows = ({self.batch.name: [case]}, {}, {"binding": ("clinic", "west")})
        with patch.object(self.batches, "_legacy_scope_rows", return_value=rows) as lookup, \
                patch.object(self.batches, "resolve_staff_actor") as authorize:
            self.assertEqual(sha256(self.download()).hexdigest(), self.batch.file_sha256)
            lookup.assert_called_once_with([self.batch.name])
            self.assertEqual(authorize.call_args.kwargs["office_id"], "west")

            def changed(*args, **kwargs):
                self.snapshot.registry_scope_sha256 = replacement

            authorize.side_effect = changed
            for replacement in (self.batches._scope_digest([["clinic", "east"]]), None):
                self.snapshot.registry_scope_sha256 = original
                with self.subTest(seal=replacement), self.assertRaisesRegex(ValueError, "could not be reconstructed"):
                    self.download()
            self.assertEqual(lookup.call_count, 3)
            self.assertEqual(len(self.events), 1)

            authorize.side_effect = None
            self.snapshot.registry_scope_sha256 = None
            self.assertEqual(sha256(self.download()).hexdigest(), self.batch.file_sha256)
            self.assertEqual(len(self.events), 2)

    def test_replaced_or_removed_provenance_blocks_download_and_audit(self):
        self.draft()
        self.submit()
        self.release()
        original = self.snapshot.manual_provenance
        for replacement in (None, "{}", original.replace(ACTOR, "other")):
            self.snapshot.manual_provenance = replacement
            with self.assertRaises(ValueError):
                self.download()
        self.snapshot.manual_provenance = None
        redacted = json.loads(self.batch.frozen_billing)
        del redacted["manual_provenance_sha256"]
        with patch.dict(self.batch, frozen_billing=json.dumps(redacted)), self.assertRaises(ValueError):
            self.download()
        self.snapshot.manual_provenance = original
        self.case.manual_actor = "other"
        with self.assertRaises(ValueError):
            self.download()
        self.assertEqual(self.events, [])

    @skipUnless(SCHEMA, "requires clinical-facts schema")
    def test_linked_unsupported_is_rechecked_at_approval_and_preserved_after_upgrade(self):
        opts = {"schema_path": SCHEMA, "billable_facts_supported": False}
        self.site.conf.update(open_practice_manual_charge_entry="linked", open_practice_mock_clinical_facts=opts)
        self.case.manual_visit_ref = REF
        self.draft()
        opts["billable_facts_supported"] = True
        with self.assertRaises(ValueError):
            self.submit()
        opts["billable_facts_supported"] = False
        self.submit()
        opts["billable_facts_supported"] = True
        self.release()
        self.assertEqual(json.loads(self.snapshot.manual_provenance)[self.case.name]["reason"],
                         "capability_unsupported")
        self.assertEqual(sha256(self.download()).hexdigest(), self.batch.file_sha256)

    def test_form_and_snapshot_fields_are_ordered_and_private(self):
        for controller in (self.cases, self.batches):
            path = Path(controller.__file__).with_suffix(".json")
            if controller == self.batches:
                path = path.parents[1] / "openpractice_claim_phi_snapshot/openpractice_claim_phi_snapshot.json"
            meta = json.loads(path.read_text("utf-8"))
            self.assertEqual(meta["field_order"], [f["fieldname"] for f in meta["fields"]])
            fields = {item["fieldname"]: item for item in meta["fields"]}
            if controller == self.batches:
                self.assertEqual(meta["permissions"], [])
                self.assertEqual(fields["manual_provenance"]["read_only"], 1)
            else:
                self.assertEqual(fields["charge_source"]["default"], "Chart")
                self.assertEqual(fields["manual_visit_ref"]["unique"], 1)
                for name in ("manual_actor", "manual_at", "manual_reason", "manual_digest"):
                    self.assertEqual(fields[name]["read_only"], 1)

    def test_an_unrelated_draft_save_does_not_reassign_the_coder(self):
        self.case.coverage_verified = 0
        self.draft()
        original = self.case.manual_at
        self.site.session.user = "second@example.invalid"
        self.case.coverage_verified = 1
        self.draft()
        self.assertEqual((self.case.manual_actor, self.case.manual_at), (ACTOR, original))
        self.case.charges[0]["charge"] = 26
        self.draft()
        self.assertEqual(self.case.manual_actor, self.site.session.user)

    def test_released_cases_cannot_forget_their_submission(self):
        self.draft()
        self.submit()
        self.release()
        self.case.previous = Document(deepcopy(dict(self.case)))
        with self.assertRaises(ValueError):
            self.case.validate()
        self.assertEqual(self.case.claim_batch, self.batch.name)


    def test_approval_locks_manual_inputs_before_release(self):
        self.draft()
        self.submit()
        self.case.previous = Document(deepcopy(dict(self.case)))
        self.case.docstatus = 0
        with self.assertRaises(ValueError):
            self.case.validate()

    def test_billing_list_filter_preserves_legacy_rows_without_exposing_linked_cases(self):
        desk = import_module("open_practice.desk_billing")
        self.site.conf.pop("open_practice_novitas_registry", None)
        condition = desk.registry_case_permission_query(ACTOR)
        # Frappe 16 can bind list filters after adding the permission clause.
        sql = "SELECT name FROM `tabOpenPractice Billing Case` WHERE name != %(excluded)s AND " + condition
        statement = sql % {"excluded": "?"}
        with closing(sqlite3.connect(":memory:")) as db:
            db.execute("""CREATE TABLE `tabOpenPractice Billing Case` (
                name TEXT, registry_binding_sha256 TEXT, chart_encounter_ref TEXT,
                charge_source TEXT, source_appointment TEXT)""")
            db.executemany("INSERT INTO `tabOpenPractice Billing Case` VALUES (?, ?, ?, ?, ?)", [
                ("standalone", None, None, None, None),
                ("legacy", "", "ordinary", "Imported", "old-visit"),
                ("legacy-flu", "", "OC-MOCK-FLU-000001", "Imported", "legacy-visit"),
                ("other", "", "ignored", None, None),
                ("bound", "a" * 64, "ordinary", None, None),
                ("linked", "", desk.REGISTRY_FLU_PREFIX + "case", None, None),
                ("prefix-only", None, desk.REGISTRY_FLU_PREFIX, None, None),
                ("manual", "", None, "Manual", "visit"),
            ])
            self.assertCountEqual(db.execute(statement, ("other",)), [("standalone",), ("legacy",), ("legacy-flu",)])

    def test_office_access_is_checked_for_a_manual_case_even_without_a_chart(self):
        desk = import_module("open_practice.desk_billing")
        self.case.source_appointment = "visit-" + "a" * 64
        self.site.db.get_value.side_effect = None
        self.site.db.get_value.return_value = SimpleNamespace(registry_practice="clinic", registry_office="office", registry_patient="patient")
        with patch.object(desk, "registry_mock_subscribers", return_value={self.case.subscriber_ref: "patient"}), \
                patch.object(desk, "_can_read_billing_office", return_value=False) as allowed:
            self.assertFalse(desk.registry_case_has_permission(self.case))
            allowed.assert_called_once_with(ACTOR, "clinic", "office")
            allowed.return_value = True
            self.assertIsNone(desk.registry_case_has_permission(self.case))

    def test_unbooked_binding_is_never_standalone_even_for_a_nonregistry_chart_ref(self):
        desk = import_module("open_practice.desk_billing")
        self.assertIsNone(desk.registry_case_has_permission(self.case, ptype="read"))
        self.case.update(docstatus=1, registry_binding_sha256=self.batches.registry_binding_fingerprint("clinic", "pat"))
        self.site.conf.update(open_practice_practicelab=1, open_practice_novitas_roster_mode="approved-synthetic",
                              open_practice_novitas_registry={"practice_id": "clinic",
                                                             "subscribers": {self.case.subscriber_ref: "pat"}})
        self.site.db.get_value.side_effect = None
        self.site.db.get_value.return_value = "office"
        with patch.object(desk, "_can_read_billing_office", return_value=False) as scoped:
            for kind, chart in (("Manual", None), ("Chart", REF)):
                self.case.update(charge_source=kind, chart_encounter_ref=chart)
                self.assertIs(desk.registry_case_has_permission(self.case, ptype="read"), False)
                scoped.assert_called_with(ACTOR, "clinic", "office")
                scoped.return_value = True
                self.assertIsNone(desk.registry_case_has_permission(self.case, ptype="read"))
                self.site.db.get_value.return_value = None
                self.assertIs(desk.registry_case_has_permission(self.case, ptype="read"), False)
                self.site.db.get_value.return_value = "office"
                scoped.return_value = False

    def test_legacy_scope_requires_booking_to_match_the_approved_binding(self):
        self.batch.claim_count = 1
        self.case.update(claim_batch=self.batch.name, source_appointment="visit",
                         registry_binding_sha256=self.batches.registry_binding_fingerprint("clinic", "original"))
        booking = Document(name="visit", registry_practice="clinic", registry_office="office",
                           registry_patient="original")
        rows = {
            "OpenPractice Billing Case": [self.case],
            self.batches.DESK_APPOINTMENT: [booking],
            "Registry Patient Role": [Document(name="original", practice="clinic", office="different")],
        }
        self.site.get_all = lambda kind, **kw: rows[kind]
        self.assertEqual(self.batches._legacy_registry_scope(self.batch), [("clinic", "office")])
        binding = self.case.registry_binding_sha256
        self.case.update(registry_binding_sha256=None, chart_encounter_ref=self.batches.REGISTRY_FLU_PREFIX + "case")
        booking.registry_patient = None
        with self.assertRaises(self.batches.RegistryAccessDenied):
            self.batches._legacy_registry_scope(self.batch)
        self.case.registry_binding_sha256 = binding
        for redirected in (("clinic", "other", "changed"), ("other-clinic", "office", "original"),
                           ("clinic", "office", None), ("clinic", None, "original"), None):
            with self.subTest(redirected=redirected):
                if redirected:
                    booking.registry_practice, booking.registry_office, booking.registry_patient = redirected
                else:
                    rows[self.batches.DESK_APPOINTMENT].clear()
                with self.assertRaises(self.batches.RegistryAccessDenied):
                    self.batches._legacy_registry_scope(self.batch)

    def test_complete_legacy_case_reads_avoid_a_second_binding_probe(self):
        legacy = [Document(name=f"legacy-{i}", claim_count=1, frozen_billing="{}",
                           phi_snapshot_ref=f"snap-{i}", snapshot_name=f"snap-{i}", submission=f"legacy-{i}")
                  for i in range(20)]
        cases = [Document(claim_batch=row.name) for row in legacy]
        cases[-1].registry_binding_sha256 = "unresolved"
        self.site.db.sql.return_value = legacy
        self.site.db.escape.side_effect = lambda name: f"'{name}'"
        self.site.get_all = Mock(side_effect=lambda kind, **kw: cases if kind == "OpenPractice Billing Case" else [])
        with patch.object(self.batches, "_readable_offices", return_value=[]):
            query = self.batches.registry_batch_permission_query("reader")
        for row in legacy[:-1]:
            self.assertIn(f"'{row.name}'", query)
        self.assertNotIn("'legacy-19'", query)
        self.site.db.exists.assert_not_called()

    def test_legacy_list_groups_reads_and_requires_each_original_office(self):
        bindings = self.batches.registry_binding_fingerprint
        visits, cases, roles = [], [], []
        batches = [Document(name=f"batch-{i}", claim_count=11, phi_snapshot_ref=f"snapshot-{i}",
                            frozen_billing="{}") for i in range(20)]
        for i, batch in enumerate(batches):
            batch.update(snapshot_name=batch.phi_snapshot_ref, submission=batch.name)
            roles.append(Document(name=f"role-{i}", practice="other", office="east"))
            cases.append(Document(claim_batch=batch.name, registry_binding_sha256=bindings("other", f"role-{i}")))
            for j in range(10):
                visit = f"visit-{i}-{j}"
                visits.append(Document(name=visit, registry_practice="clinic", registry_office="west",
                                       registry_patient=f"patient-{j}"))
                cases.append(Document(claim_batch=batch.name, source_appointment=visit,
                                      registry_binding_sha256=bindings("clinic", f"patient-{j}")))
        # Each bad submission must be denied without changing the others.
        batches[0].claim_count += 1
        batches[1].submission = "wrong"
        roles[2].office = "west"
        visits[30].registry_patient = "redirected"
        roles[4].name = "reassigned"
        visits[50].registry_office = "east"
        visits[60].registry_patient = None
        cases[6 * 11 + 1].registry_binding_sha256 = None
        batches[7].snapshot_name = "wrong"
        batches[8].registry_scope_sha256 = "wrong"
        batches[9].registry_scope_sha256 = self.batches._scope_digest([("clinic", "west"), ("other", "east")])
        tables = {"OpenPractice Billing Case": cases, self.batches.DESK_APPOINTMENT: visits,
                  "Registry Patient Role": roles}

        def read(kind, **kwargs):
            if kind == "OpenPractice Billing Case":
                self.assertEqual(set(kwargs["filters"]["claim_batch"][1]), {batch.name for batch in batches})
            if kind == self.batches.DESK_APPOINTMENT:
                self.assertEqual(set(kwargs["filters"]["name"][1]), {row.name for row in visits})
            return tables[kind]

        self.site.get_all = Mock(side_effect=read)
        self.site.db.sql.return_value = batches
        self.site.db.escape.side_effect = lambda text: f"'{text}'"
        grants = [("clinic", "west"), ("other", "east")]
        with patch.object(self.batches, "_readable_offices", return_value=grants) as offices, \
                patch.object(self.batches, "resolve_staff_actor") as resolve:
            query = self.batches.registry_batch_permission_query("reader")
            for i, batch in enumerate(batches):
                self.assertEqual(f"'{batch.name}'" in query, i >= 9)
            offices.assert_called_once_with("reader")
            resolve.assert_not_called()
            self.site.db.get_value.assert_not_called()
            self.assertCountEqual([entry.args[0] for entry in self.site.get_all.call_args_list], list(tables))
            # No permission or patient lookup may survive the request.
            roles[10].office = "west"
            self.assertNotIn("'batch-10'", self.batches.registry_batch_permission_query("reader"))
            grants.pop()
            self.assertNotIn("'batch-9'", self.batches.registry_batch_permission_query("reader"))

    def test_partial_roster_change_requires_original_office_and_historical_evidence(self):
        desk = import_module("open_practice.desk_billing")
        ref = self.case.subscriber_ref
        self.case.update(source_appointment="visit", docstatus=1, claim_batch=self.batch.name,
                         registry_binding_sha256=self.batches.registry_binding_fingerprint("clinic", "original"))
        self.site.conf.update(open_practice_practicelab=1, open_practice_novitas_roster_mode="approved-synthetic")
        self.site.db.get_value.side_effect = None
        visit = SimpleNamespace(registry_practice="clinic", registry_office="office", registry_patient="original")
        self.site.db.get_value.return_value = visit
        with patch.object(desk, "_can_read_billing_office", return_value=True):
            for mappings in ({"other": "other-patient"}, {ref: "replacement", "other": "other-patient"},
                             {ref: "original", "second": "original"}):
                with self.subTest(mappings=mappings):
                    self.site.conf["open_practice_novitas_registry"] = {"practice_id": "clinic", "subscribers": mappings}
                    self.assertIsNone(desk.registry_case_has_permission(self.case, ptype="read"))
                    for action in ("write", "submit", "delete"):
                        self.assertIs(desk.registry_case_has_permission(self.case, ptype=action), False)
                    with patch.dict(self.case, claim_batch=None):
                        self.assertIs(desk.registry_case_has_permission(self.case, ptype="read"), False)
                    with patch.dict(self.case, registry_binding_sha256="unrelated"):
                        self.assertIs(desk.registry_case_has_permission(self.case, ptype="read"), False)
                    self.roles.remove("OpenPractice Billing Evidence")
                    try:
                        self.assertIs(desk.registry_case_has_permission(self.case, ptype="read"), False)
                    finally:
                        self.roles.add("OpenPractice Billing Evidence")

    def test_released_case_read_can_use_its_original_binding_after_roster_removal(self):
        desk = import_module("open_practice.desk_billing")
        self.site.conf.update(open_practice_practicelab=1, open_practice_novitas_test=1)
        self.site.db.get_value.side_effect = None
        visit = SimpleNamespace(registry_practice="clinic", registry_office="office", registry_patient="patient-a")
        self.site.db.get_value.return_value = visit
        self.case.update(
            source_appointment="synthetic-visit", claim_batch=self.batch.name, docstatus=1,
            registry_binding_sha256=self.batches.registry_binding_fingerprint("clinic", "patient-a"),
        )
        with patch.object(desk, "_can_read_billing_office", return_value=True) as scoped:
            self.assertIsNone(desk.registry_case_has_permission(self.case, ptype="read"))
            scoped.assert_called_once_with(ACTOR, "clinic", "office")
            for attr, changed in (("registry_binding_sha256", "unrelated"), ("docstatus", 0), ("claim_batch", "")):
                with patch.dict(self.case, {attr: changed}):
                    self.assertFalse(desk.registry_case_has_permission(self.case, ptype="read"))
            for action in ("submit", "write", "delete"):
                self.assertFalse(desk.registry_case_has_permission(self.case, ptype=action))
            with patch.dict(self.site.conf, open_practice_novitas_test=0):
                self.assertFalse(desk.registry_case_has_permission(self.case, ptype="read"))
            for role in sorted(self.roles):
                self.roles.remove(role)
                self.assertFalse(desk.registry_case_has_permission(self.case, ptype="read"))
                self.roles.add(role)
            scoped.return_value = False
            self.assertFalse(desk.registry_case_has_permission(self.case, ptype="read"))

    def test_unsealed_snapshot_must_exist_and_belong_to_the_batch(self):
        self.batch.update(phi_snapshot_ref="frozen", frozen_billing=json.dumps({"registry_scope": []}))
        permit = self.batches.registry_batch_has_permission
        for snapshot in (None, Document(name="frozen", submission="different"),
                         Document(name="another", submission=self.batch.name)):
            self.snapshot = snapshot
            self.assertFalse(permit(self.batch, ptype="read"))
        self.snapshot = Document(name="frozen", submission=self.batch.name)
        self.assertIsNone(permit(self.batch, ptype="read"))
        self.site.db.exists.return_value = True
        self.assertFalse(permit(self.batch, ptype="read"))

    def test_redacted_batch_access_requires_every_sealed_office_for_the_requested_user(self):
        scope = [["p", "a"], ["p", "b"]]
        self.batch.update(phi_snapshot_ref="frozen", frozen_billing=json.dumps({"registry_scope": scope}))
        self.site.db.get_value.side_effect = None
        self.site.db.get_value.return_value = Document(
            name="frozen", submission=self.batch.name, registry_scope_sha256=self.batches._scope_digest(scope),
        )
        permit = self.batches.registry_batch_has_permission
        with patch.object(self.batches, "resolve_staff_actor") as staff:
            self.assertIsNone(permit(self.batch, user="reviewer", ptype="read"))
            self.assertEqual([c.args[0] for c in staff.call_args_list], ["reviewer", "reviewer"])
            self.assertEqual([c.kwargs["office_id"] for c in staff.call_args_list], ["a", "b"])
            staff.side_effect = [None, self.batches.RegistryAccessDenied()]
            self.assertFalse(permit(self.batch, user="reviewer", ptype="read"))
            staff.reset_mock(side_effect=True)
            self.batch.frozen_billing = json.dumps({"registry_scope": [scope[0]]})
            self.assertFalse(permit(self.batch, ptype="read"))
            self.batch.frozen_billing = "{"
            self.assertFalse(permit(self.batch, ptype="read"))
            staff.assert_not_called()
            self.batch.update(frozen_billing=None, phi_snapshot_ref=None)
            self.assertFalse(permit(self.batch, ptype="read"))
