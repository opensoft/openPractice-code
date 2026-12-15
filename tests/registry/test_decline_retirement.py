"""PR-15. Declining a duplicate never grants permission to change identity."""

import re
import sqlite3
from dataclasses import replace
from datetime import datetime
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

import open_practice
import open_practice.registry as registry
from open_practice.registry.authority import AuthorityMember
from open_practice.registry.context import RegistryActor
from open_practice.registry import dependencies
from open_practice.registry.dependencies import RetirementEvidence
from open_practice.registry.tokens import RegistryTokens
from open_practice.registry.transport import ApiFault

# Submodules imported against the fake bench must not shadow later test imports.
with (
    patch.dict(vars(open_practice)), patch.dict(vars(registry)),
    patch.dict("sys.modules", {"frappe": Mock(), "frappe.utils": Mock()}),
):
    from open_practice.site import registry_binding_fingerprint
    from open_practice.registry.api import v1
    from open_practice.registry import duplicate_retirement as retirement, fact_commands


PRACTICE = "synthetic-practice"
ACTOR = RegistryActor("reviewer", "reviewer-party", "registrar", PRACTICE, None)
TARGET = {"kind": "duplicate_retirement", "practice_id": PRACTICE, "review_id": "review"}


class DeclineRetirementTest(TestCase):
    def override(self, module, attr, **kwargs):
        change = patch.object(module, attr, **kwargs)
        self.addCleanup(change.stop)
        return change.start()

    def setUp(self):
        self.site = Mock()
        self.site.conf = {}
        self.override(retirement.effects, "frappe", new=self.site)
        self.site.db.sql.return_value = []
        self.site.session.sid = "reviewer-session"
        self.override(retirement, "frappe", new=self.site)
        self.tokens = RegistryTokens(b"r" * 32)
        self.override(v1, "_handle_key", return_value=self.tokens)
        self.actor = self.override(retirement, "_actor", return_value=ACTOR)
        self.roster = [
            AuthorityMember(role, role + "-party", "human", ("registrar",), act_role="registrar")
            for role in ("proposer", "linker", "reviewer")
        ]
        self.override(retirement.reviews, "authority_roster", return_value=self.roster)
        self.readable = self.override(retirement.reviews, "readable_roster", return_value={
            "proposer", "linker", "reviewer",
        })
        self.override(retirement.same_person, "protected_members", side_effect=lambda practice, party: {party})
        self.override(retirement.same_person, "members", return_value={"party-a", "party-b"})
        self.override(retirement.reviews, "work_now", return_value=datetime(2026, 3, 14, 0, 0))
        bench = patch.dict("sys.modules", {"frappe": self.site, "frappe.utils": Mock()})
        bench.start()
        self.addCleanup(bench.stop)
        self.evidence = self.override(dependencies, "retirement_evidence", return_value=RetirementEvidence(ehr_state="none"))
        self.history = self.override(dependencies, "has_link_history", return_value=False)
        self.site.db.get_value.side_effect = lambda table, *args, **kw: (
            "America/Denver" if table == "Registry Practice" else self.site.db.get_value.return_value
        )
        self.site.db.get_value.return_value = "open"
        self.checkpoint = self.override(retirement.audit, "record_held_work")
        self.parallel = []
        self.site.db.get_values.side_effect = lambda table, *args, **kw: {
            retirement.REVIEW: [(row.name, row.party_a, row.party_b, row.proposer_roster) for row in self.parallel],
            retirement.WORK: [("work", "a", "b"), ("reverse", "b", "a")],
            retirement.desk.APPOINTMENT: [],
            retirement.same_person.EDGE: [("edge", "linker", "link-v1")],
            "Registry Roster Binding": [("linker-party",)],
        }[table]
        self.patients = {
            key: dict(patient_id=key, revision=key + "-v1", office_id="office", party_id="party-" + key,
                      active=True, legal_name={"single": "Synthetic " + key}, birth_date="1980-01-01")
            for key in ("a", "b")
        }
        self.get_patient = self.override(
            retirement.patients, "get_patient", side_effect=lambda practice, key: self.patients[key],
        )
        self.action = dict(duplicate_patient_id="a", staying_patient_id="b", effective_on="2026-03-13",
                           expected_duplicate_revision="a-v1", expected_staying_revision="b-v1")
        self.review = SimpleNamespace(
            name="review", revision="pending", practice=PRACTICE, state="pending", proposer_roster="proposer",
            owner_roster="reviewer", decider_roster=None, route="independent",
            party_a="party-a", party_b="party-b", proposal_event="proposal", due_at=retirement.reviews.review_due(),
            intent_digest=self.tokens.fingerprint("duplicate-retirement-proposal", self.action),
        )
        self.load = self.override(retirement.identity_reviews, "_load", return_value=self.review)
        self.override(retirement.identity_reviews, "frappe", new=self.site)
        basis = retirement._current(PRACTICE, *self.patients.values(), self.action, self.tokens)[0]
        self.events = {"proposal": {"action": self.action, "basis": basis, "relationship_work": "work"}}
        self.override(retirement.audit, "read_event_after", side_effect=lambda p, key, **kw: self.events[key])
        self.audit = self.override(retirement.audit, "record_event", side_effect=self.record)
        self.handoff = self.override(retirement.gateway_handoff, "record_retirement")
        self.site.db.set_value.side_effect = self.save
        self.detail = v1._read_review(TARGET, PRACTICE, "read")
        self.assertTrue(self.detail["can_decide"])
        self.payload = dict(TARGET, decision="reject", review_revision="pending", comparison=self.detail["comparison"])

    def record(self, actor, *, action, **kwargs):
        self.events[action] = kwargs.get("after")
        return action

    def save(self, table, key, changes):
        if table == retirement.WORK:
            self.assertIn(key, ("work", "reverse"))
            self.assertEqual(changes, {"state": "resolved"})
            return
        if table == retirement.REVIEW and key != self.review.name:
            row, = [row for row in self.parallel if row.name == key]
            self.assertEqual(set(changes), {"state", "revision", "decision_event", "owner_roster", "route"})
            vars(row).update(changes)
            return
        self.assertEqual((table, key), (retirement.REVIEW, "review"))
        vars(self.review).update(changes)

    def decide(self, **changes):
        return v1._decide_review({**self.payload, **changes}, PRACTICE, "decline")

    def _desk_bookings(self, rows):
        original = self.site.db.get_values.side_effect

        def query(table, filters, fields, **options):
            if table != retirement.desk.APPOINTMENT:
                return original(table, filters, fields, **options)
            self.assertTrue(options["for_update"])
            self.assertEqual(filters["registry_practice"], PRACTICE)
            self.assertEqual(filters["registry_patient"], "a")
            day = filters["day"]
            matching = []
            for patient, date, slot in rows:
                if patient != filters["registry_patient"]:
                    continue
                if isinstance(day, list):
                    self.assertEqual(day[0], ">")
                    if date <= day[1]:
                        continue
                elif date != day:
                    continue
                matching.append((slot if fields == "slot" else "visit",))
            return matching

        self.site.db.get_values.side_effect = query

    def _journal_pair(self, left, right):
        self.site.conf = {"ehr_exchange": {"role": "practice"}}
        self.evidence.return_value = None
        self.override(retirement.effects, "journal_target", side_effect=[left, right])
        return retirement._current(PRACTICE, *self.patients.values(), self.action, self.tokens)

    def test_distinct_native_targets_require_one_ehr_review_even_without_retirement_feed(self):
        active = {"state": "active", "reference": "sealed-A"}
        pending = {"state": "pending", "reference": "sealed-B"}
        _, blocker, _, _, evidence = self._journal_pair(active, pending)
        self.assertEqual(blocker, "ehr_identity_conflict")
        self.assertEqual(evidence[-1], {"journal_targets": [active, pending]})

    def test_native_targets_cannot_authorize_retirement_without_independent_activity(self):
        first = {"state": "active", "reference": "same"}
        _, blocker, *_ = self._journal_pair(first, dict(first, state="pending"))
        self.assertEqual(blocker, "dependency_unavailable")

    def test_missing_target_does_not_imply_conflict_or_authorize_retirement(self):
        _, blocker, *_ = self._journal_pair(None, {"state": "pending", "reference": "target"})
        self.assertEqual(blocker, "dependency_unavailable")

    def test_confirmed_patient_groups_are_required_before_disclosing_conflict(self):
        self.override(retirement.same_person, "members", return_value={"party-a"})
        _, blocker, *_ = self._journal_pair({"state": "active", "reference": "one"},
                                            {"state": "pending", "reference": "two"})
        self.assertEqual(blocker, "different_identity_groups")

    def _native_target(self, rows):
        from importlib import import_module

        self.site.conf = {"ehr_exchange": {"role": "practice"}}
        journal = SimpleNamespace(route=SimpleNamespace(ehr_issuer="synthetic-ehr"))
        with patch.object(import_module("open_practice.registry.ehr_staff"), "indexed_links", return_value=(journal, rows)) as lookup:
            result = retirement.effects.journal_target(PRACTICE, "a", "office", self.tokens)
        lookup.assert_called_once_with(
            {"practice_id": PRACTICE, "patient_id": "a", "office_id": "office"},
        )
        return result

    def test_journal_conflict_key_is_stable_and_does_not_expose_chart_references(self):
        first = dict(issuer="synthetic-ehr", namespace="openchart", value="SYNTHETIC-E1")
        other = dict(first, value="SYNTHETIC-E2")
        active = self._native_target([dict(state="active", target=first)])

        def selected(ref):
            return self._native_target([dict(state="pending", mode="link_existing", subject={"ehr_patient": ref})])

        self.assertFalse(retirement.effects.distinct_targets(active, selected(first)))
        self.assertTrue(retirement.effects.distinct_targets(active, selected(other)))
        self.assertNotIn(first["value"], str(active))
        self.assertEqual(set(active), {"reference", "state"})
        self.assertIsNone(selected(dict(first, issuer="another-chart")))
        self.assertIsNone(selected(dict(first, namespace="other")))
        self.assertIsNone(selected(dict(first, value="")))

    def test_journal_comparison_needs_one_known_target_per_patient(self):
        self.assertIsNone(self._native_target([]))
        self.assertIsNone(self._native_target([dict(state="pending", mode="create_new")]))
        self.assertIsNone(self._native_target([dict(state="active"), dict(state="pending")]))

    def test_unreadable_journal_cannot_clear_an_activity_hold(self):
        from open_practice.ehr_contract import EhrRefusal
        from importlib import import_module

        self.evidence.return_value = None
        self.site.conf = {"ehr_exchange": {"role": "practice"}}
        from open_practice.ehr_wire import Refused
        staff = import_module("open_practice.registry.ehr_staff")
        for refusal in (EhrRefusal(), Refused("exchange_disabled")):
            with patch.object(staff, "indexed_links", side_effect=refusal):
                _, reason, *_ = retirement._current(PRACTICE, *self.patients.values(), self.action, self.tokens)
                self.assertEqual(reason, "dependency_unavailable")

    def test_pending_legacy_approval_cannot_establish_a_target(self):
        for fields in ({}, {"subject": {}}, {"subject": None}):
            self.assertIsNone(self._native_target([dict(state="pending", mode="link_existing", **fields)]))

    def test_identifiable_review_keeps_its_target_without_enabling_pending_publication(self):
        from open_practice.registry.ehr_staff import _publication_links

        target = dict(issuer="synthetic-ehr", namespace="openchart", value="SYNTHETIC-E1")
        active = dict(state="active", target=target)
        pending = dict(state="pending", subject={"ehr_patient": target}, mode="link_existing")
        review = dict(state="identity_review", target=target)
        revoked = dict(state="revoked", target=target)
        comparison = dict(state="comparison_required", target=target)
        self.assertEqual(_publication_links((None, [pending, review, revoked, comparison, active]))[1], [review, active])
        for current in (active, pending, review, comparison):
            self.assertEqual(self._native_target([revoked, current])["reference"], self._native_target([active])["reference"])
        self.assertIsNone(self._native_target([revoked]))
        self.assertIsNone(self._native_target([dict(state="identity_review", target=None)]))

    def test_repeated_approvals_for_one_target_preserve_the_other_patients_conflict(self):
        target = dict(issuer="synthetic-ehr", namespace="openchart", value="SYNTHETIC-E1")
        active = dict(state="active", target=target)
        pending = dict(state="pending", mode="link_existing", subject={"ehr_patient": target})
        other = dict(active, target=dict(target, value="SYNTHETIC-E2"))
        expected = self._native_target([active])
        for entries in ([active, pending], [pending, active]):
            actual = self._native_target(entries)
            self.assertEqual(actual, expected)
            self.assertTrue(retirement.effects.distinct_targets(actual, self._native_target([other])))
        self.assertIsNone(self._native_target([other, pending]))
        self.assertIsNone(self._native_target([active, dict(state="pending", mode="link_existing")]))

    def test_native_conflict_work_is_owned_by_signer_and_reused_in_reverse_order(self):
        effects = retirement.effects
        store = {}
        targets = {"a": {"state": "active", "reference": "one"}, "b": {"state": "pending", "reference": "two"}}

        def lookup(table, name, field, *, for_update):
            self.assertEqual((table, field, for_update), (effects.DUPLICATE_WORK, "name", True))
            return name if name in store else None

        def insert(doc):
            def save(*, ignore_permissions, set_name):
                self.assertNotIn(set_name, store)
                store[set_name] = dict(doc)
            return SimpleNamespace(insert=save)

        self.site.db.get_value.side_effect = lookup
        self.site.get_doc.side_effect = insert
        self.override(effects.audit, "record_held_work")
        self.override(effects.audit, "record_event")
        self.override(effects, "_patient_parties", return_value={"a": "A", "b": "B"})
        self.override(effects, "_source_evidence", return_value={"a": None, "b": None})
        self.override(effects.charge_reconciliation, "record_link_charges")
        self.override(effects, "practice_calendar_day", return_value=None)
        effects.record_link_effects(ACTOR, {"A"}, {"B"}, "signed", tokens=self.tokens,
                                    request_id="link", targets=targets)
        (name, row), = store.items()
        self.assertEqual((row["kind"], row["state"], row["owner_roster"]),
                         ("ehr_identity_conflict", "open", ACTOR.roster_id))
        self.assertNotIn("reference", row)
        work = effects.record_duplicate_work(replace(ACTOR, roster_id="other"), ("b", "a"), row["kind"],
                                             tokens=self.tokens, request_id="reverse")
        self.assertEqual(work, name)
        self.assertEqual(store, {name: row})

    def _desk_activity(self):
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        db.create_function("regexp", 2, lambda pattern, value: bool(value and re.fullmatch(pattern, value)))
        db.executescript("""
            CREATE TABLE `tabOpenPractice Desk Appointment`
                (name PRIMARY KEY, registry_practice, registry_patient, stage);
            CREATE TABLE `tabOpenPractice Billing Case`
                (name PRIMARY KEY, source_appointment UNIQUE, docstatus, claim_batch, registry_binding_sha256);
            CREATE TABLE `tabOpenPractice Claim Batch`
                (name PRIMARY KEY, docstatus, portal_reference, file_sha256, upload_file_sha256, frozen_billing, phi_snapshot_ref);
        """)

        def query(sql, values):
            # SQLite already compares text case-sensitively. The MariaDB bench checks the locks.
            query_text = sql.strip().replace("BINARY ", "").removesuffix(" NOWAIT")
            self.assertTrue(query_text.endswith("FOR UPDATE"))
            return db.execute(query_text.removesuffix("FOR UPDATE").replace("%s", "?"), values).fetchall()

        self.site.db.sql.side_effect = query
        return db

    def test_desk_visit_after_comparison_holds_retirement_through_wrap_up(self):
        db = self._desk_activity()
        db.execute("INSERT INTO `tabOpenPractice Desk Appointment` VALUES ('visit', ?, 'a', 'started')", (PRACTICE,))
        work = self.override(retirement.effects, "record_duplicate_work", return_value="visit-work")
        command = {**self.action, "practice_id": PRACTICE, "review_id": "review", "review_revision": "pending",
                   "comparison": self.detail["comparison"], "confirmed_comparison": True}
        for stage in ("started", "ended", "wrapped"):
            with self.subTest(stage=stage):
                db.execute("UPDATE `tabOpenPractice Desk Appointment` SET stage=?", (stage,))
                held = v1._read_review(TARGET, PRACTICE, "after-start")
                self.assertEqual(held["blocker"], "uncharged_visit")
                self.assertFalse(held["can_decide"])
                self.assertIsNone(held["comparison"])
                result = retirement.retire(command, PRACTICE, "sign", tokens=self.tokens)
                self.assertEqual(result, retirement.RetirementHold("uncharged_visit", "visit-work"))
                self.assertEqual(work.call_args.kwargs["owner"], "proposer")
                sources = work.call_args.kwargs["evidence"]
                self.assertFalse(sources[0]["uncharged_visit"])
                self.assertEqual(sources[-1], {
                    "desk_hold": "uncharged_visit",
                    "reference": self.tokens.fingerprint("duplicate-desk-hold", [PRACTICE, "uncharged_visit", "visit"]),
                })
        self.site.db.set_value.assert_not_called()
        self.handoff.assert_not_called()

    def test_desk_work_clears_only_for_the_submitted_charge(self):
        db = self._desk_activity()
        db.execute("INSERT INTO `tabOpenPractice Desk Appointment` VALUES ('visit', ?, 'a', 'wrapped')", (PRACTICE,))
        db.execute("INSERT INTO `tabOpenPractice Billing Case` VALUES ('case', 'visit', 0, NULL, ?)",
                   (registry_binding_fingerprint(PRACTICE, "a"),))

        def blocker():
            return v1._read_review(TARGET, PRACTICE, "charge")["blocker"]

        self.assertEqual(blocker(), "uncharged_visit")
        db.execute("UPDATE `tabOpenPractice Billing Case` SET docstatus=1")
        self.assertEqual(blocker(), "unbilled_charge")
        db.execute("UPDATE `tabOpenPractice Billing Case` SET claim_batch='batch'")
        db.execute("INSERT INTO `tabOpenPractice Claim Batch` VALUES ('batch', 1, NULL, ?, NULL, '{}', 'ref')",
                   ("a" * 64,))
        self.assertEqual(blocker(), "unbilled_charge")
        db.execute("UPDATE `tabOpenPractice Claim Batch` SET portal_reference='test', upload_file_sha256='other'")
        self.assertEqual(blocker(), "unbilled_charge")
        db.execute("UPDATE `tabOpenPractice Claim Batch` SET upload_file_sha256=file_sha256")
        self.assertTrue(v1._read_review(TARGET, PRACTICE, "submitted")["can_decide"])
        self.evidence.return_value = RetirementEvidence(ehr_state="none", unbilled_charge=True)
        self.assertEqual(blocker(), "unbilled_charge")
        self.evidence.return_value = RetirementEvidence(ehr_state="none", claim_in_flight=True, open_balance=True)
        db.execute("INSERT INTO `tabOpenPractice Desk Appointment` VALUES ('second', ?, 'a', 'started')", (PRACTICE,))
        self.assertEqual(blocker(), "uncharged_visit")

    def test_desk_activity_is_scoped_to_the_retiring_patient(self):
        db = self._desk_activity()
        db.executemany("INSERT INTO `tabOpenPractice Desk Appointment` VALUES (?, ?, ?, ?)", [
            ("other", "outside", "a", "started"), ("survivor", PRACTICE, "b", "wrapped"),
            ("earlier-slot", PRACTICE, "a", "scheduled"),
        ])
        self.assertTrue(v1._read_review(TARGET, PRACTICE, "still-clear")["can_decide"])
        self.evidence.return_value = None
        self.assertEqual(v1._read_review(TARGET, PRACTICE, "unknown")["blocker"], "dependency_unavailable")


    def test_approved_charge_without_appointment_holds_an_existing_signature(self):
        db = self._desk_activity()
        db.executemany("INSERT INTO `tabOpenPractice Billing Case` VALUES (?, NULL, 1, NULL, ?)", [
            ("other", registry_binding_fingerprint("outside", "a")),
            ("staying", registry_binding_fingerprint(PRACTICE, "b")),
        ])
        self.assertTrue(v1._read_review(TARGET, PRACTICE, "unrelated")["can_decide"])
        db.execute("INSERT INTO `tabOpenPractice Billing Case` VALUES ('direct', NULL, 1, 'batch', ?)",
                   (registry_binding_fingerprint(PRACTICE, "a"),))
        db.execute("INSERT INTO `tabOpenPractice Claim Batch` VALUES ('batch', 1, 'test', ?, ?, '{}', 'ref')",
                   ("a" * 64, "b" * 64))
        work = self.override(retirement.effects, "record_duplicate_work", return_value="charge-work")
        command = {**self.action, "practice_id": PRACTICE, "review_id": "review", "review_revision": "pending",
                   "comparison": self.detail["comparison"], "confirmed_comparison": True}
        self.assertEqual(v1._read_review(TARGET, PRACTICE, "held")["blocker"], "unbilled_charge")
        self.assertEqual(retirement.retire(command, PRACTICE, "sign", tokens=self.tokens),
                         retirement.RetirementHold("unbilled_charge", "charge-work"))
        self.assertEqual(work.call_args.kwargs["owner"], "proposer")
        self.assertEqual(work.call_args.kwargs["evidence"][-1]["desk_hold"], "unbilled_charge")
        self.site.db.set_value.assert_not_called()
        self.handoff.assert_not_called()
        db.execute("UPDATE `tabOpenPractice Claim Batch` SET upload_file_sha256=file_sha256")
        self.assertTrue(v1._read_review(TARGET, PRACTICE, "submitted")["can_decide"])

    def test_another_binding_cannot_clear_a_wrapped_visit(self):
        db = self._desk_activity()
        db.execute("INSERT INTO `tabOpenPractice Desk Appointment` VALUES ('visit', ?, 'a', 'wrapped')", (PRACTICE,))
        db.execute("INSERT INTO `tabOpenPractice Billing Case` VALUES ('case', 'visit', 1, 'batch', ?)",
                   (registry_binding_fingerprint(PRACTICE, "b"),))
        db.execute("INSERT INTO `tabOpenPractice Claim Batch` VALUES ('batch', 1, 'test', ?, ?, '{}', 'ref')",
                   ("a" * 64, "a" * 64))
        self.assertEqual(v1._read_review(TARGET, PRACTICE, "wrong-link")["blocker"], "uncharged_visit")

    def test_incomplete_submission_cannot_clear_a_charge(self):
        db = self._desk_activity()
        db.execute("INSERT INTO `tabOpenPractice Billing Case` VALUES ('direct', NULL, 1, 'batch', ?)",
                   (registry_binding_fingerprint(PRACTICE, "a"),))
        digest = "a" * 64
        valid = (1, "test", digest, digest, "{}", "snapshot")
        for index, value in ((0, 0), (1, None), (1, " "), (2, "short"), (2, "g" * 64), (2, "A" * 64),
                             (3, "A" * 64), (3, "b" * 64), (4, None), (4, ""), (5, None), (5, " ")):
            with self.subTest(field=index, value=value):
                row = list(valid)
                row[index] = value
                if index == 2:
                    row[3] = value
                db.execute("REPLACE INTO `tabOpenPractice Claim Batch` VALUES ('batch', ?, ?, ?, ?, ?, ?)", row)
                self.assertEqual(v1._read_review(TARGET, PRACTICE, "held")["blocker"], "unbilled_charge")
        db.execute("REPLACE INTO `tabOpenPractice Claim Batch` VALUES ('batch', ?, ?, ?, ?, ?, ?)", valid)
        self.assertTrue(v1._read_review(TARGET, PRACTICE, "released")["can_decide"])

    def test_contended_billing_check_holds_and_can_retry(self):
        self.site.QueryTimeoutError = TimeoutError
        self.site.db.sql.side_effect = [[], TimeoutError()]
        work = self.override(retirement.effects, "record_duplicate_work", return_value="retry-work")
        command = {**self.action, "practice_id": PRACTICE, "review_id": "review", "review_revision": "pending",
                   "comparison": self.detail["comparison"], "confirmed_comparison": True}
        self.assertEqual(retirement.retire(command, PRACTICE, "sign", tokens=self.tokens),
                         retirement.RetirementHold("dependency_unavailable", "retry-work"))
        self.assertEqual(work.call_args.kwargs["owner"], "proposer")
        for call in self.site.db.sql.call_args_list:
            self.assertTrue(call.args[0].strip().endswith("FOR UPDATE NOWAIT"))
        self.site.db.set_value.assert_not_called()
        self.handoff.assert_not_called()
        self.site.db.sql.side_effect = None
        self.assertTrue(v1._read_review(TARGET, PRACTICE, "release")["can_decide"])
    def test_booking_later_today_blocks_signature_until_rebooked(self):
        # The reviewer compared the pair in setUp. Scheduling then booked the duplicate.
        rows = [("a", "2026-03-13", "19:10-06:00")]
        self._desk_bookings(rows)
        blocked = v1._read_review(TARGET, PRACTICE, "later-today")
        self.assertEqual(blocked["blocker"], "future_appointment")
        self.assertFalse(blocked["can_decide"])
        self.assertIsNone(blocked["comparison"])
        work = self.override(retirement.effects, "record_duplicate_work", return_value="booking-work")
        result = retirement.retire({**self.action, "practice_id": PRACTICE, "review_id": "review",
                                    "review_revision": "pending", "comparison": self.detail["comparison"],
                                    "confirmed_comparison": True}, PRACTICE, "sign", tokens=self.tokens)
        self.assertEqual(result, retirement.RetirementHold("future_appointment", "booking-work"))
        self.assertEqual(work.call_args.kwargs["owner"], "proposer")
        self.site.db.set_value.assert_not_called()
        self.handoff.assert_not_called()
        self.assertTrue(all(row["active"] for row in self.patients.values()))

        # The scheduling owner supplies a refreshed view after rebooking on the staying record.
        rows[:] = [("b", "2026-03-13", "19:10")]
        self.assertTrue(v1._read_review(TARGET, PRACTICE, "rebooked")["can_decide"])
        self.evidence.return_value = RetirementEvidence(ehr_state="none", uncharged_visit=True)
        self.assertEqual(v1._read_review(TARGET, PRACTICE, "other-work")["blocker"], "uncharged_visit")

    def test_new_link_after_review_invalidates_the_earlier_absence_evidence(self):
        self.assertTrue(self.detail["can_decide"])
        for linked in ("a", "b"):
            with self.subTest(patient=linked):
                self.history.side_effect = lambda practice, patient: practice == PRACTICE and patient == linked
                held = v1._read_review(TARGET, PRACTICE, "link-appeared")
                self.assertEqual(held["blocker"], "dependency_unavailable")
                self.assertFalse(held["can_decide"])
                self.assertIsNone(held["comparison"])

    def test_only_a_future_slot_blocks_after_cancellation(self):
        rows = [("a", "2026-03-13", "17:10"), ("a", "2026-03-20", "09:10")]
        self._desk_bookings(rows)
        self.assertEqual(v1._read_review(TARGET, PRACTICE, "next-week")["blocker"], "future_appointment")
        rows.pop()
        self.assertTrue(v1._read_review(TARGET, PRACTICE, "cancelled")["can_decide"])
        rows.append(("a", "2026-03-13", "18:01"))
        self.assertEqual(v1._read_review(TARGET, PRACTICE, "new")["blocker"], "future_appointment")

    def test_retirement_after_booking_hold_records_and_replays_the_same_receipt(self):
        rows = [("a", "2026-03-13", "19:10")]
        self._desk_bookings(rows)
        self.assertEqual(v1._read_review(TARGET, PRACTICE, "before")["blocker"], "future_appointment")
        rows.clear()
        fresh = v1._read_review(TARGET, PRACTICE, "after")
        command = {**self.action, "practice_id": PRACTICE, "review_id": "review",
                   "review_revision": fresh["review_revision"], "comparison": fresh["comparison"],
                   "confirmed_comparison": True}
        self.handoff.return_value = "handoff"
        self.site.db.set_value.side_effect = lambda table, key, changes: (
            self.patients[key].update(changes) if table == "Registry Patient Role" else self.save(table, key, changes)
        )
        with patch.object(fact_commands, "datetime", wraps=datetime) as clock:
            clock.now.return_value = datetime.fromisoformat("2026-03-14T00:00:00+00:00")
            receipt = retirement.retire(command, PRACTICE, "sign", tokens=self.tokens)
        self.assertEqual(receipt["status"], "approved")
        self.assertFalse(receipt["duplicate_active"])
        self.assertEqual(receipt["gateway_handoff_id"], "handoff")
        self.assertFalse(self.patients["a"]["active"])
        self.assertTrue(self.patients["b"]["active"])
        self.assertEqual(self.events["retire_duplicate"]["receipt"], receipt)
        self.assertEqual(retirement.retire(command, PRACTICE, "retry", tokens=self.tokens), receipt)
        self.handoff.assert_called_once()
        self.assertEqual(self.site.db.set_value.call_count, 2)

    def test_repeated_hour_protects_the_later_possible_start(self):
        self._desk_bookings([("a", "2026-11-01", "01:10")])
        # 01:30 MDT precedes the second 01:10. At 01:30 MST both occurrences have passed.
        retirement.reviews.work_now.return_value = datetime(2026, 11, 1, 7, 30)
        self.assertEqual(v1._read_review(TARGET, PRACTICE, "first")["blocker"], "future_appointment")
        retirement.reviews.work_now.return_value = datetime(2026, 11, 1, 8, 30)
        self.assertTrue(v1._read_review(TARGET, PRACTICE, "second")["can_decide"])

    def test_a_missing_or_unreadable_local_minute_does_not_clear_the_booking(self):
        rows = [("a", "2026-03-13", "invalid")]
        self._desk_bookings(rows)
        self.assertEqual(v1._read_review(TARGET, PRACTICE, "invalid")["blocker"], "future_appointment")
        # Denver skips 02:30 during the spring transition. It cannot be treated as past at 01:45.
        rows[:] = [("a", "2026-03-08", "02:30")]
        retirement.reviews.work_now.return_value = datetime(2026, 3, 8, 8, 45)
        self.assertEqual(v1._read_review(TARGET, PRACTICE, "gap")["blocker"], "future_appointment")

    def test_decline_is_final_attributed_and_replay_safe(self):
        self.assertNotEqual(self.detail["duplicate"]["legal_name"], self.detail["staying"]["legal_name"])
        result = self.decide()
        self.assertEqual((result["status"], self.review.state, self.review.decider_roster),
                         ("rejected", "rejected", "reviewer"))
        self.assertEqual(self.audit.call_args.args[0], ACTOR)
        self.assertEqual(self.audit.call_args.kwargs["action"], "decline_duplicate_retirement")
        self.assertEqual(self.decide(), result)
        self.assertEqual(self.audit.call_count, 2)  # One comparison and one refusal.
        self.assertFalse(v1._read_review(TARGET, PRACTICE, "reload")["can_decide"])
        with self.assertRaisesRegex(ApiFault, "stale_revision"):
            retirement.retire({**self.action, "practice_id": PRACTICE, "review_id": "review",
                               "review_revision": "pending", "comparison": self.detail["comparison"],
                               "confirmed_comparison": True}, PRACTICE, "late", tokens=self.tokens)
        self.assertEqual(self.site.db.set_value.call_count, 3)
        self.checkpoint.assert_called_once_with(
            ACTOR, [(retirement.WORK, "work"), (retirement.WORK, "reverse")], request_id="decline",
        )
        self.handoff.assert_not_called()
        self.assertTrue(all(row["active"] for row in self.patients.values()))

    def test_resolved_work_blocks_parallel_retirement_even_with_a_valid_comparison(self):
        self.site.db.get_value.return_value = "resolved"
        detail = v1._read_review(TARGET, PRACTICE, "reload")
        self.assertTrue(detail["stale_proposal"])
        self.assertFalse(detail["can_decide"])
        self.assertIsNone(detail["comparison"])
        with self.assertRaisesRegex(ApiFault, "stale_revision"):
            self.decide()
        with self.assertRaisesRegex(ApiFault, "stale_revision"):
            retirement.retire({**self.action, "practice_id": PRACTICE, "review_id": "review",
                               "review_revision": "pending", "comparison": self.detail["comparison"],
                               "confirmed_comparison": True}, PRACTICE, "late", tokens=self.tokens)
        self.site.db.set_value.assert_not_called()
        self.handoff.assert_not_called()

    def test_old_approval_after_a_patient_change_does_not_create_a_second_hold(self):
        self.site.db.get_value.return_value = "resolved"
        self.patients["a"]["revision"] = "changed"
        work = self.override(retirement.effects, "record_duplicate_work")
        with self.assertRaisesRegex(ApiFault, "stale_revision"):
            retirement.retire({**self.action, "practice_id": PRACTICE, "review_id": "review",
                               "review_revision": "pending", "comparison": self.detail["comparison"],
                               "confirmed_comparison": True}, PRACTICE, "late", tokens=self.tokens)
        work.assert_not_called()
        self.site.db.set_value.assert_not_called()

    def test_decline_supersedes_parallel_requests_before_queue_projection(self):
        self.parallel = [SimpleNamespace(**{**vars(self.review), "name": f"old-{i:02d}"}) for i in range(29)]
        for row in self.parallel[::2]:
            row.party_a, row.party_b = row.party_b, row.party_a
        fresh = SimpleNamespace(**{**vars(self.review), "name": "fresh"})
        self.decide()
        event = self.events["decline_duplicate_retirement"]
        self.assertEqual(event["superseded_reviews"], [row.name for row in self.parallel])
        for row in self.parallel:
            self.assertEqual((row.state, row.decider_roster, row.decision_event),
                             ("superseded", None, self.review.decision_event))
            self.assertNotEqual(row.revision, "pending")

        def queue(doctype, filters, **kwargs):
            self.assertEqual(filters, {"practice": PRACTICE, "kind": retirement.KIND, "state": "pending"})
            return [row for row in [*self.parallel, fresh] if row.state == filters["state"]], None

        self.load.return_value = fresh
        self.override(retirement.owner_links, "page", side_effect=queue)
        proposal = self.override(retirement, "_read_proposal", return_value=self.events["proposal"])
        self.get_patient.reset_mock()
        with patch.object(retirement, "_current", side_effect=AssertionError("Listing read clinical data")):
            result = retirement.list_reviews({"practice_id": PRACTICE}, PRACTICE, "queue", tokens=self.tokens)
        self.assertEqual([row["review_id"] for row in result["items"]], ["fresh"])
        self.assertIsNone(result["next_cursor"])
        proposal.assert_called_once_with(fresh, self.tokens)
        self.assertEqual(self.get_patient.call_count, 2)

    def test_supersession_keeps_the_reassigned_reviewer_without_a_second_decision(self):
        former = replace(ACTOR, roster_id="z-former", party_id="z-former-party")
        self.roster.append(AuthorityMember("z-former", "z-former-party", "human", ("registrar",),
                                           act_role="registrar"))
        self.readable.return_value.add("z-former")
        other = SimpleNamespace(**{**vars(self.review), "name": "sibling", "owner_roster": "z-former"})
        self.parallel = [other]
        self.load.return_value = other
        self.actor.return_value = former
        target = dict(TARGET, review_id=other.name)
        with self.assertRaisesRegex(ApiFault, "not_found"):
            v1._read_review(target, PRACTICE, "rerouted")
        self.actor.return_value = ACTOR
        before = v1._read_review(target, PRACTICE, "new-reviewer")
        self.assertTrue(before["can_decide"])
        self.load.return_value = self.review
        self.decide()
        self.load.return_value = other
        self.actor.return_value = former
        with self.assertRaisesRegex(ApiFault, "not_found"):
            v1._read_review(target, PRACTICE, "former-reviewer")
        self.actor.return_value = ACTOR
        stale = v1._read_review(target, PRACTICE, "current-reviewer")
        self.assertEqual(stale["status"], "superseded")
        self.assertFalse(stale["can_decide"])
        self.assertIsNone(other.decider_roster)
        with self.assertRaisesRegex(ApiFault, "stale_revision"):
            retirement.retire({**self.action, "practice_id": PRACTICE, "review_id": other.name,
                               "review_revision": before["review_revision"], "comparison": before["comparison"],
                               "confirmed_comparison": True}, PRACTICE, "late", tokens=self.tokens)

    def test_other_proposers_use_their_own_route_even_if_one_lost_access(self):
        for proposer in ("reviewer", "departed"):
            self.parallel.append(SimpleNamespace(**{
                **vars(self.review), "name": proposer + "-request", "proposer_roster": proposer,
                "owner_roster": "old-assignee",
            }))
        self.decide()
        other, departed = self.parallel
        self.assertEqual((other.owner_roster, other.route), ("proposer", "independent"))
        self.assertEqual((departed.owner_roster, departed.route), ("departed", "awaiting_independent_reviewer"))
        self.assertTrue(all(row.state == "superseded" and not row.decider_roster for row in self.parallel))

    def test_decline_cannot_approve_or_end_an_edge(self):
        for fields in ({"decision": "approve"}, {"edge_id": "edge"}, {"reason_code": "mistaken"},
                       {"decider_roster": "reviewer"}, {"confirmed_comparison": True}):
            with self.subTest(fields=fields), self.assertRaisesRegex(ApiFault, "invalid_request"):
                self.decide(**fields)
        self.site.db.set_value.assert_not_called()

    def test_decline_checks_the_named_reviewer_and_both_read_grants(self):
        for role in ("proposer", "linker"):
            self.actor.return_value = replace(ACTOR, roster_id=role, party_id=role + "-party")
            with self.subTest(role=role), self.assertRaises(ApiFault):
                self.decide()
        self.actor.return_value = ACTOR
        self.readable.return_value = {"proposer", "linker"}
        with self.assertRaisesRegex(ApiFault, "not_found"):
            self.decide()
        self.site.db.set_value.assert_not_called()

    def test_decline_checks_session_revision_and_current_patient_basis(self):
        self.site.session.sid = "other-session"
        with self.assertRaisesRegex(ApiFault, "refresh_search"):
            self.decide()
        self.site.session.sid = "reviewer-session"
        with self.assertRaisesRegex(ApiFault, "stale_revision"):
            self.decide(review_revision="old")
        self.patients["b"]["revision"] = "changed"
        with self.assertRaisesRegex(ApiFault, "stale_revision"):
            self.decide()
        self.site.db.set_value.assert_not_called()

    def test_refusal_fails_closed_when_audit_is_unavailable(self):
        self.audit.side_effect = retirement.audit.AuditUnavailable("offline")
        with self.assertRaises(retirement.audit.AuditUnavailable):
            self.decide()
        self.site.db.set_value.assert_not_called()
