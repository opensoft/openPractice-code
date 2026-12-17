from hashlib import sha256
from unittest import TestCase

from claimlab.x837p import parse
from open_practice.billing import build_test_batch
from open_practice.novitas_ack import correlate_acknowledgment, correlate_with_claims
from open_practice.tests.test_billing import FLU_SETTINGS, NOW, sample_flu_case


def wrap_report(outbound, body, *, version, group, delimiter="*", component=":", terminator="~"):
    isa, gs, *_ = parse(outbound.decode("ascii"))
    ack_isa = [
        "ISA", "00", " " * 10, "00", " " * 10, isa[7], isa[8], isa[5], isa[6],
        "261126", "1031", "^", "00501", "000000611", "0", "T", component,
    ]
    report = [
        ack_isa, ("GS", group, gs[3], gs[2], "20261126", "1031", "611", "X", version),
        *body, ("SE", str(len(body) + 1), "0002"), ("GE", "1", "611"), ("IEA", "1", "000000611"),
    ]
    return ("\r\n".join(delimiter.join(row) + terminator for row in report) + "\r\n").encode("ascii")


def mismatched_report_isa_party(report, position):
    element = report[3:4]
    header = report[:106].split(element)
    header[position] = b"WRONG-PARTNER  "
    return element.join(header) + report[106:]


def response_999(outbound, *, code="A", transaction=False):
    _, gs, st, *_ = parse(outbound.decode("ascii"))
    body = [("ST", "999", "0002", "005010X231A1"), ("AK1", "HC", gs[6], gs[8])]
    if transaction:
        body += [("AK2", "837", st[2], st[3]), ("IK5", code)]
    body.append(("AK9", code, "1", "1", "0" if code == "R" else "1"))
    return wrap_report(outbound, body, version="005010X231A1", group="FA")


def response_ta1(outbound, *, status="R", code="024"):
    isa, *_ = parse(outbound.decode("ascii"))
    envelope = list(isa)
    envelope[5:9] = isa[7:9] + isa[5:7]
    envelope[13:15] = ["000000611", "0"]
    segments = [envelope, ("TA1", isa[13], isa[9], isa[10], status, code), ("IEA", "0", envelope[13])]
    return ("~\r\n".join("*".join(row) for row in segments) + "~\r\n").encode("ascii")


def response_277(outbound, *, rejected=(), receiver_rejection=False, provider_rejection=False,
                 provider_status=True, provider_tax_id=None, summary_counts=False, service_rejected=(),
                 delimiter="*", component=":", terminator="~", payer_controls=None):
    _, _, _, bht, *rows = parse(outbound.decode("ascii"))
    claims = [row[1] for row in rows if row[0] == "CLM"]
    rejected_count = len(claims) if receiver_rejection or provider_rejection else len(rejected)
    accepted_count = len(claims) - rejected_count
    body = [
        ("ST", "277", "0002", "005010X214"), ("BHT", "0085", "08", "ACK-TEST-1", "20261126", "1031", "TH"),
        ("HL", "1", "", "20", "1"), ("NM1", "AY", "2", "SYNTHETIC PAYER"),
        ("TRN", "1", "SYNTHETIC-PAYER-TRACE"),
        ("HL", "2", "1", "21", "1" if not receiver_rejection or provider_rejection else "0"),
        ("NM1", "41", "2", "SYNTHETIC SUBMITTER"),
        ("TRN", "2", bht[3]),
        ("STC", component.join(("A7", "21") if receiver_rejection else ("A2", "20")),
         "20261126", "U" if receiver_rejection else "WQ"),
    ]
    if summary_counts:
        body += [("QTY", "90", str(accepted_count)), ("QTY", "AA", str(rejected_count))]
    if not receiver_rejection or provider_rejection:
        provider, = [row for row in rows if row[:2] == ["NM1", "85"]]
        identifier = ("XX", provider[9]) if provider_tax_id is None else ("FI", provider_tax_id)
        body += [("HL", "3", "2", "19", "0" if provider_rejection else "1"),
                 ("NM1", "85", "2", "SYNTHETIC PROVIDER", "", "", "", "", *identifier),
                 ("TRN", "1", "SYNTHETIC-PROVIDER-TRACE")]
        if provider_status:
            body.append(("STC", component.join(("A7", "21") if provider_rejection else ("A2", "20")),
                         "20261126", "U" if provider_rejection else "WQ"))
        if summary_counts:
            body += [("QTY", "QA", str(accepted_count)), ("QTY", "QC", str(rejected_count))]
        for index, claim in enumerate([] if provider_rejection else claims, start=4):
            body += [("HL", str(index), "3", "PT"), ("NM1", "IL", "1", "SYNTHETIC PATIENT"),
                     ("TRN", "2", claim),
                     ("STC", component.join(("A7", "21") if claim in rejected else ("A2", "20")),
                      "20261126", "U" if claim in rejected else "WQ")]
            if payer_controls and claim in payer_controls:
                body.append(("REF", "1K", payer_controls[claim]))
            if claim in service_rejected:
                body += [("SVC", component.join(("HC", "G0008")), "25", "0", "", "", "1"),
                         ("STC", component.join(("A7", "21")), "20261126", "U")]
    return wrap_report(outbound, body, version="005010X214", group="HN", delimiter=delimiter,
                       component=component, terminator=terminator)


def rewrap(outbound, raw):
    """Recount segments after editing synthetic 277CA loops."""
    body = [row.strip().split("*") for row in raw.decode().strip().split("~")[2:-4]]
    return wrap_report(outbound, body, version="005010X214", group="HN")


class NovitasAcknowledgmentTest(TestCase):
    def setUp(self):
        case = sample_flu_case("60")
        self.outbound = build_test_batch(FLU_SETTINGS, [case], control_number=121, now=NOW)
        self.claim_id = case["name"]
        self.next_outbound = build_test_batch(FLU_SETTINGS, [case], control_number=122, now=NOW)

    def test_matches_ta1_rejection_to_the_frozen_test_interchange(self):
        report = response_ta1(self.outbound)
        result = correlate_acknowledgment(self.outbound, report)
        self.assertEqual((result.kind, result.status, result.scope, result.note_code, result.report_sha256),
                         ("TA1", "Rejected", "interchange", "024", sha256(report).hexdigest()))

    def test_ta1_refuses_other_interchanges_and_unconfirmed_rejection(self):
        report = response_ta1(self.outbound)
        for invalid in (
            response_ta1(self.next_outbound),
            report.replace(b"*1030*R*", b"*1031*R*"),
            report.replace(b"DEMOCO01", b"OTHERCO1"),
            report.replace(b"*0*T*:", b"*0*P*:"),
            report.replace(b"IEA*0*000000611", b"IEA*1*000000611"),
            report.replace(b"IEA*0*000000611", b"IEA*0*000000612"),
            response_ta1(self.outbound, status="A", code="000"),
            response_ta1(self.outbound, code="000"),
        ):
            self.assertNotEqual(invalid, report)
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                correlate_acknowledgment(self.outbound, invalid)

    def test_ta1_must_stand_outside_the_downstream_functional_group(self):
        ta1, = [row for row in parse(response_ta1(self.outbound).decode("ascii")) if row[0] == "TA1"]
        _, _, st, ak1, ak9, *_ = parse(response_999(self.outbound).decode("ascii"))
        mixed = wrap_report(self.outbound, [st, ak1, ta1, ak9], version="005010X231A1", group="FA")
        with self.assertRaises(ValueError):
            correlate_acknowledgment(self.outbound, mixed)

    def test_matches_group_and_optional_transaction_in_999(self):
        for code, transaction, status in (
            ("A", False, "Accepted"), ("A", True, "Accepted"), ("E", True, "Accepted with errors"),
            ("R", True, "Rejected"), ("R", False, "Rejected"),
        ):
            with self.subTest(code=code, transaction=transaction):
                report = response_999(self.outbound, code=code, transaction=transaction)
                result = correlate_acknowledgment(self.outbound, report)
                self.assertEqual((result.kind, result.status, result.report_sha256),
                                 ("999", status, sha256(report).hexdigest()))

    def test_999_refuses_wrong_group_transaction_partners_or_counts(self):
        report = response_999(self.outbound, transaction=True)
        for altered in (
            response_999(self.next_outbound, transaction=True),
            report.replace(b"AK2*837*0001", b"AK2*837*0009"),
            report.replace(b"GS*FA*04112*DEMOCO01", b"GS*FA*04111*DEMOCO01"),
            report.replace(b"AK9*A*1*1*1", b"AK9*A*1*1*0"),
            report.replace(b"IK5*A", b"IK5*R"),
        ):
            with self.assertRaises(ValueError):
                correlate_acknowledgment(self.outbound, altered)

    def test_999_and_277ca_refuse_mismatched_interchange_parties(self):
        for generate in (response_999, response_277):
            report = generate(self.outbound)
            for position in (6, 8):
                with self.subTest(report=generate.__name__, isa_position=position):
                    altered = mismatched_report_isa_party(report, position)
                    self.assertNotEqual(altered[:106], report[:106])
                    self.assertEqual(altered[106:], report[106:])
                    with self.assertRaisesRegex(ValueError, "does not match the Colorado test trading partners"):
                        correlate_acknowledgment(self.outbound, altered)

    def test_277ca_matches_transaction_and_every_claim_with_its_own_delimiters(self):
        report = response_277(self.outbound, summary_counts=True, delimiter="|", component=">", terminator="!")
        result = correlate_acknowledgment(self.outbound, report)
        self.assertEqual((result.kind, result.status, result.scope, result.report_sha256),
                         ("277CA", "Accepted", "claim", sha256(report).hexdigest()))

    def test_277ca_reports_claim_provider_and_receiver_rejections_separately(self):
        for report, scope in (
            (response_277(self.outbound, rejected={self.claim_id}), "claim"),
            (response_277(self.outbound, provider_rejection=True), "provider"),
            (response_277(self.outbound, receiver_rejection=True), "transaction"),
        ):
            with self.subTest(scope=scope):
                result = correlate_acknowledgment(self.outbound, report)
                self.assertEqual((result.status, result.scope), ("Rejected", scope))

    def test_277ca_refuses_unassigned_status_and_service_lines(self):
        raw = response_277(self.outbound, summary_counts=True)
        rejection = b"STC*A7:21*20261126*U~"
        service = b"SVC*HC:G0008*25*0***1~"
        trace = f"TRN*2*{self.claim_id}~".encode("ascii")
        for marker, orphan in (
            (b"HL*1*", rejection), (b"HL*1*", service),
            (b"HL*2*", rejection), (b"HL*2*", service),
            (b"HL*3*", service), (b"HL*4*", service),
            (trace, rejection), (trace, service), (trace, service + rejection),
        ):
            with self.subTest(marker=marker, orphan=orphan):
                self.assertEqual(raw.count(marker), 1)
                report = rewrap(self.outbound, raw.replace(marker, orphan + marker))
                with self.assertRaises(ValueError):
                    correlate_acknowledgment(self.outbound, report)

    def test_277ca_holds_claim_acceptance_with_service_line_rejection(self):
        claims = {self.claim_id}
        invalid = response_277(self.outbound, service_rejected=claims, summary_counts=True)
        with self.assertRaisesRegex(ValueError, "service-line rejection conflicts with claim acceptance"):
            correlate_acknowledgment(self.outbound, invalid)

        rejected = response_277(self.outbound, rejected=claims, service_rejected=claims, summary_counts=True)
        result = correlate_acknowledgment(self.outbound, rejected)
        self.assertEqual((result.kind, result.status, result.scope, result.report_sha256),
                         ("277CA", "Rejected", "claim", sha256(rejected).hexdigest()))

    def test_277ca_refuses_rejection_categories_with_an_acceptance_action(self):
        report = response_277(self.outbound, summary_counts=True)
        acceptance = b"STC*A2:20*20261126*WQ~"
        for original, conflicting in (
            (acceptance, b"STC*A3:21*20261126*WQ~"),
            (acceptance, b"STC*A2:20*20261126*WQ*25******A6:21~"),
            (acceptance, b"STC*A2:20*20261126*WQ*25******A1:19*A8:496~"),
        ):
            with self.subTest(conflicting=conflicting):
                prefix, separator, suffix = report.rpartition(original)
                self.assertEqual(separator, original)
                with self.assertRaisesRegex(ValueError, "status categories conflict"):
                    correlate_acknowledgment(self.outbound, prefix + conflicting + suffix)

    def test_277ca_retains_consistent_supplemental_rejection_details(self):
        report = response_277(self.outbound, rejected={self.claim_id})
        rejection = b"STC*A7:21*20261126*U~"
        prefix, separator, suffix = report.rpartition(rejection)
        self.assertEqual(separator, rejection)
        conflicting = prefix + b"STC*A7:21*20261126*U*25******A2:20~" + suffix
        with self.assertRaisesRegex(ValueError, "status categories conflict"):
            correlate_acknowledgment(self.outbound, conflicting)

        rejected = prefix + b"STC*A7:21*20261126*U*25******A7:504*A8:496~" + suffix
        result = correlate_acknowledgment(self.outbound, rejected)
        self.assertEqual((result.status, result.scope, result.report_sha256),
                         ("Rejected", "claim", sha256(rejected).hexdigest()))

    def test_277ca_matches_receiver_and_provider_rejections_in_one_report(self):
        report = response_277(self.outbound, receiver_rejection=True, provider_rejection=True,
                              provider_tax_id=FLU_SETTINGS["tax_id"])
        result = correlate_acknowledgment(self.outbound, report)
        self.assertEqual((result.status, result.scope, result.report_sha256),
                         ("Rejected", "transaction", sha256(report).hexdigest()))
        for unrelated in (self.next_outbound, build_test_batch(
            {**FLU_SETTINGS, "tax_id": "111111111"}, [sample_flu_case("60")], control_number=121, now=NOW,
        )):
            with self.assertRaises(ValueError) as failure:
                correlate_acknowledgment(unrelated, report)
            self.assertNotIn(FLU_SETTINGS["tax_id"], str(failure.exception))

    def test_277ca_matches_provider_tax_id_and_requires_consistent_nested_results(self):
        report = response_277(self.outbound, provider_rejection=True, provider_tax_id=FLU_SETTINGS["tax_id"])
        result = correlate_acknowledgment(self.outbound, report)
        self.assertEqual((result.status, result.scope), ("Rejected", "provider"))
        conflicting = response_277(self.outbound).replace(
            b"STC*A2:20*20261126*WQ", b"STC*A7:21*20261126*U", 1,
        )
        with self.assertRaises(ValueError):
            correlate_acknowledgment(self.outbound, conflicting)

    def test_277ca_matches_complete_claims_without_a_provider_status_segment(self):
        for rejected in ((), {self.claim_id}):
            report = response_277(self.outbound, rejected=rejected, provider_status=False)
            result = correlate_acknowledgment(self.outbound, report)
            self.assertEqual((result.status, result.scope), ("Rejected" if rejected else "Accepted", "claim"))
        with self.assertRaises(ValueError):
            correlate_acknowledgment(
                # Synthetic 90000000x provider fixtures. See tests/registry/fixture-provenance.md.
                self.outbound, report.replace(b"XX*9000000015", b"XX*1111111111"),
            )

    def test_277ca_refuses_wrong_batch_or_claim_and_unconfirmed_status(self):
        report = response_277(self.outbound)
        for altered in (
            response_277(self.next_outbound),
            report.replace(self.claim_id.encode("ascii"), b"OPC-000000099"),
            report.replace(b"HL*4*3*PT", b"HL*4*2*PT"),
            report.replace(b"STC*A2:20*20261126*WQ", b"STC*A1:19*20261126*WQ"),
            report.replace(b"005010X214", b"005010X212"),
            response_277(self.outbound, provider_rejection=True).replace(b"XX*9000000015", b"XX*1111111111"),
        ):
            with self.assertRaises(ValueError) as failure:
                correlate_acknowledgment(self.outbound, altered)
            self.assertNotIn(self.claim_id, str(failure.exception))
            self.assertNotIn("SYNTHETIC PATIENT", str(failure.exception))

    def test_277ca_requires_complete_report_and_preserves_any_rejection(self):
        first = sample_flu_case("60")
        second = {**first, "name": "OPC-000000002"}
        mixed = build_test_batch(FLU_SETTINGS, [first, second], control_number=121, now=NOW)
        self.assertEqual(correlate_acknowledgment(mixed, response_277(mixed, rejected={second["name"]})).status,
                         "Rejected")
        with self.assertRaises(ValueError):
            correlate_acknowledgment(mixed, response_277(self.outbound))

    def test_mixed_claims_use_traces_and_only_the_accepted_claims_own_payer_number(self):
        first = sample_flu_case("60")
        second = {**first, "name": "OPC-000000002"}
        outbound = build_test_batch(FLU_SETTINGS, [first, second], control_number=121, now=NOW)
        payload = response_277(outbound, rejected={second["name"]}, summary_counts=True,
                               payer_controls={first["name"]: "000017X", second["name"]: "IGNORED123"},
                               delimiter="|", component=">", terminator="!")
        # One patient, two tracking loops in the reverse of submission order.
        body = [seg.split("|") for seg in payload.decode().strip().split("!\r\n")[2:-3]]
        traces = [i for i, row in enumerate(body) if row[:2] == ["TRN", "2"]]
        _, start, other = traces
        report = wrap_report(outbound, body[:start] + body[other:] + body[start:other - 2],
                             version="005010X214", group="HN", delimiter="|", component=">", terminator="!")
        summary, rows = correlate_with_claims(outbound, report)
        self.assertEqual(summary, correlate_acknowledgment(outbound, report))
        self.assertEqual(summary.status, "Rejected")
        self.assertEqual([(r.case, r.status, r.payer_control) for r in rows], [
            (first["name"], "Accepted", "000017X"), (second["name"], "Rejected", None),
        ])
        for value in (first["name"], second["name"], "000017X"):
            self.assertNotIn(value, repr((summary, rows)))
        self.assertNotIn("claims", vars(summary))

    def test_no_control_inferred_from_a_trace_unrelated_loop_or_ambiguous_reference(self):
        raw = response_277(self.outbound, payer_controls={self.claim_id: "000017X"})
        segment = b"REF*1K*000017X~"
        for change in (b"REF*D9*000017X~", b"REF*1K*~", b"REF*1K*<script>~", b"REF*1K*001^002~",
                       b"REF*1K*000017X*OTHER~", b"REF*1K*000017X~REF*1K*000018X~",
                       b"REF*1K*000017X~REF*1K*000017X~"):
            with self.subTest(change=change):
                report = raw.replace(segment, change)
                _, (result,) = correlate_with_claims(self.outbound, rewrap(self.outbound, report))
                self.assertIsNone(result.payer_control)
        for anchor in (b"HL*4*", b"TRN*2*" + self.claim_id.encode()):
            report = response_277(self.outbound).replace(anchor, segment + anchor)
            _, (result,) = correlate_with_claims(self.outbound, rewrap(self.outbound, report))
            self.assertIsNone(result.payer_control)

    def test_ambiguous_payer_numbers_are_unavailable_without_losing_valid_statuses(self):
        first = sample_flu_case("60")
        second = dict(first, name="OPC-000000002")
        outbound = build_test_batch(FLU_SETTINGS, [first, second], control_number=121, now=NOW)
        raw = response_277(outbound, payer_controls={first["name"]: "123-456"})
        repeated = response_277(outbound, payer_controls={first["name"]: "0017", second["name"]: "0017"})
        for report in (repeated, raw.replace(b"^", b"-", 1), raw.replace(b"*T*:", b"*T*-").replace(b"A2:", b"A2-")):
            summary, rows = correlate_with_claims(outbound, report)
            self.assertEqual(summary.status, "Accepted")
            self.assertEqual([row.payer_control for row in rows], [None, None])

    def test_a_number_shared_with_a_rejected_claim_is_ambiguous_in_either_order(self):
        first = sample_flu_case("60")
        second = dict(first, name="OPC-000000002")
        third = dict(first, name="OPC-000000003")
        outbound = build_test_batch(FLU_SETTINGS, [first, second, third], control_number=121, now=NOW)
        for rejected in (first["name"], second["name"]):
            for extra in (b"", b"REF*1K*OTHER~"):
                with self.subTest(rejected=rejected, extra=extra):
                    controls = {first["name"]: "000017X", second["name"]: "000017X", third["name"]: "000019Z"}
                    controls[rejected] = "TEMP"
                    raw = response_277(outbound, rejected={rejected}, payer_controls=controls, summary_counts=True)
                    report = rewrap(outbound, raw.replace(b"REF*1K*TEMP~", extra + b"REF*1K*000017X~"))
                    summary, rows = correlate_with_claims(outbound, report)
                    self.assertEqual((summary.status, summary.report_sha256), ("Rejected", sha256(report).hexdigest()))
                    self.assertEqual([row.status for row in rows], [
                        "Rejected" if case["name"] == rejected else "Accepted" for case in (first, second, third)
                    ])
                    self.assertEqual([row.payer_control for row in rows], [None, None, "000019Z"])

    def test_a_second_claim_cannot_reuse_one_of_an_ambiguous_claims_controls(self):
        first = sample_flu_case("60")
        second = dict(first, name="OPC-000000002")
        third = dict(first, name="OPC-000000003")
        outbound = build_test_batch(FLU_SETTINGS, [first, second, third], control_number=121, now=NOW)
        for ambiguous, single in ((first, second), (second, first)):
            for extra in ("000017X", "000018Y"):
                with self.subTest(ambiguous=ambiguous["name"], extra=extra):
                    raw = response_277(outbound, payer_controls={
                        ambiguous["name"]: "TEMP", single["name"]: "000017X", third["name"]: "000019Z",
                    })
                    refs = f"REF*1K*000017X~REF*1K*{extra}~".encode("ascii")
                    report = rewrap(outbound, raw.replace(b"REF*1K*TEMP~", refs))
                    summary, rows = correlate_with_claims(outbound, report)
                    self.assertEqual((summary.status, summary.report_sha256), ("Accepted", sha256(report).hexdigest()))
                    self.assertEqual([(r.case, r.status, r.payer_control) for r in rows], [
                        (first["name"], "Accepted", None), (second["name"], "Accepted", None),
                        (third["name"], "Accepted", "000019Z"),
                    ])

    def test_aggregate_rejections_and_file_reports_never_invent_individual_claim_outcomes(self):
        for report in (response_ta1(self.outbound), response_999(self.outbound),
                       response_277(self.outbound, receiver_rejection=True),
                       response_277(self.outbound, provider_rejection=True)):
            self.assertEqual(correlate_with_claims(self.outbound, report),
                             (correlate_acknowledgment(self.outbound, report), ()))

    def test_277ca_requires_claim_counts_to_agree_at_receiver_and_provider_levels(self):
        report = response_277(self.outbound, summary_counts=True)
        self.assertEqual(correlate_acknowledgment(self.outbound, report).status, "Accepted")
        self.assertEqual(correlate_acknowledgment(self.outbound, report.replace(b"QTY*90*1~", b"QTY*90*1.0~")).status,
                         "Accepted")
        for original, replacement in (
            (b"QTY*90*1~", b"QTY*90*0~"),
            (b"QTY*AA*0~", b"QTY*AA*1~"),
            (b"QTY*QA*1~", b"QTY*QA*0~"),
            (b"QTY*QC*0~", b"QTY*QC*1~"),
            (b"QTY*AA*0~", b"QTY*90*1~"),
            (b"QTY*QA*1~", b"QTY*QA*1.5~"),
        ):
            with self.subTest(qualifier=original), self.assertRaisesRegex(ValueError, "277CA claim quantities"):
                correlate_acknowledgment(self.outbound, report.replace(original, replacement))

    def test_277ca_reconciles_aggregate_rejection_against_all_frozen_claims(self):
        for flags, qualifier, scope in (
            ({"receiver_rejection": True}, b"AA", "transaction"),
            ({"provider_rejection": True}, b"QC", "provider"),
        ):
            with self.subTest(scope=scope):
                report = response_277(self.outbound, summary_counts=True, **flags)
                result = correlate_acknowledgment(self.outbound, report)
                self.assertEqual((result.status, result.scope), ("Rejected", scope))
                prefix = b"QTY*" + qualifier + b"*"
                with self.assertRaisesRegex(ValueError, "277CA claim quantities"):
                    correlate_acknowledgment(self.outbound, report.replace(prefix + b"1~", prefix + b"0~"))

    def test_refuses_unwrapped_simulator_output_truncation_or_invalid_envelopes(self):
        report = response_999(self.outbound)
        for altered in (b'{"simulated": true, "status": "accepted"}', report[:-10], report.replace(b"GE*1*611", b"GE*1*612"),
                        report.replace(b"IEA*1*000000611", b"IEA*1*000000612")):
            with self.assertRaises(ValueError):
                correlate_acknowledgment(self.outbound, altered)
