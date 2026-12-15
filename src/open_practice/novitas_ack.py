"""Correlate raw Colorado test acknowledgments with a frozen 837P."""

import re
from collections import Counter
from dataclasses import dataclass, field
from hashlib import sha256
from itertools import takewhile


MAX_REPORT_BYTES = 1024 * 1024
_FILE_CODES = {"A": "Accepted", "E": "Accepted with errors", "R": "Rejected"}
_VALID_GROUPS = {"837": ("HC", "005010X222A1"), "999": ("FA", "005010X231A1"),
                 "277": ("HN", "005010X214")}
_ENVELOPE_TAGS = {"ISA", "GS", "ST", "SE", "GE", "IEA", "TA1"}
_REJECTION_CATEGORIES = {"A3", "A6", "A7", "A8"}
_ADJUDICATION_ACCEPTANCE_CATEGORIES = {"A2", "A5"}


@dataclass(frozen=True)
class Acknowledgment:
    kind: str
    status: str
    scope: str
    report_sha256: str
    note_code: str | None = None


@dataclass(frozen=True)
class ClaimResult:
    """Restricted 2200D evidence, ordered by the original 837P."""
    case: str = field(repr=False)
    status: str
    payer_control: str | None = field(repr=False)


@dataclass(frozen=True)
class _Transaction:
    kind: str
    parties: tuple[str, str]
    group: str
    control: str
    version: str
    usage: str
    component: str
    body: list[list[str]]


def _read_interchange(payload):
    try:
        text = payload.decode("ascii")
    except UnicodeDecodeError:
        raise ValueError("X12 evidence must use ASCII.") from None
    if len(text) < 106 or not text.startswith("ISA"):
        raise ValueError("A complete X12 interchange is required.")
    element, repetition, component, terminator = (text[index] for index in (3, 82, 104, 105))
    if (len({element, repetition, component, terminator}) != 4
            or any(not re.fullmatch(r"[!-~]", char) or char.isalnum()
                   for char in (element, repetition, component, terminator))):
        raise ValueError("The X12 interchange delimiters are invalid.")
    *parts, remainder = text.split(terminator)
    if remainder.strip("\r\n") or len(parts) < 3:
        raise ValueError("The X12 interchange is incomplete.")
    segments = [part.strip("\r\n").split(element) for part in parts]
    isa, *contents, iea = segments
    if (len(isa) != 17 or isa[0] != "ISA" or isa[16] != component or isa[12] != "00501"
            or not re.fullmatch(r"[0-9]{9}", isa[13]) or len(iea) != 3
            or iea[0] != "IEA" or iea[2] != isa[13]):
        raise ValueError("The X12 interchange envelope is invalid.")
    return isa, contents, iea


def _read_transaction(isa, contents, iea):
    if len(contents) < 4:
        raise ValueError("The X12 interchange is incomplete.")
    gs, st, *body, se, ge = contents
    if (len(gs) != 9 or len(st) != 4 or len(se) != 3 or len(ge) != 3
            or [gs[0], st[0], se[0], ge[0]] != ["GS", "ST", "SE", "GE"]
            or any(not re.fullmatch(r"[A-Z0-9]{2,3}", row[0]) or row[0] in _ENVELOPE_TAGS for row in body)
            or se[2] != st[2] or ge[1:] != ["1", gs[6]] or iea[1] != "1"
            or not re.fullmatch(r"[0-9]{1,9}", se[1]) or int(se[1]) != len(body) + 2
            or not re.fullmatch(r"[0-9]{1,9}", gs[6])
            or not gs[2] or not gs[3] or not re.fullmatch(r"[A-Z0-9]{4,9}", st[2])):
        raise ValueError("The X12 evidence must contain one valid group and transaction.")
    if (gs[1], st[3]) != _VALID_GROUPS.get(st[1]) or gs[8] != st[3]:
        raise ValueError("The X12 acknowledgment type or version is unsupported.")
    return _Transaction(st[1], (gs[2], gs[3]), gs[6], st[2], st[3], isa[15], isa[16], body)


def _ta1_status(outbound_isa, report_isa, contents, iea, digest):
    if (len(contents) != 1 or iea[1] != "0" or report_isa[15] != "T"
            or [report_isa[6], report_isa[8]] != [outbound_isa[8], outbound_isa[6]]):
        raise ValueError("The TA1 does not match the frozen Colorado test interchange.")
    row = contents[0]
    if len(row) != 6 or row[1:4] != [outbound_isa[13], outbound_isa[9], outbound_isa[10]]:
        raise ValueError("The TA1 control number, date and time must match the frozen submission.")
    if row[4] != "R" or not re.fullmatch(r"[0-9]{3}", row[5]) or row[5] == "000":
        raise ValueError("Supply a TA1 reporting an interchange rejection with an error code.")
    return Acknowledgment("TA1", "Rejected", "interchange", digest, row[5])


def _one(segments, name, minimum_fields):
    matches = [row for row in segments if row[0] == name]
    if len(matches) != 1 or len(matches[0]) < minimum_fields:
        raise ValueError("A required X12 correlation segment is missing or ambiguous.")
    return matches[0]


def _file_status(outbound, report):
    group = _one(report.body, "AK1", 3)
    result = _one(report.body, "AK9", 5)
    if (report.body[0] != group or report.body[-1] != result or group[1] != "HC"
            or not re.fullmatch(r"[0-9]{1,9}", group[2]) or int(group[2]) != int(outbound.group)
            or (len(group) > 3 and group[3] and group[3] != outbound.version)):
        raise ValueError("The 999 group does not match the frozen submission.")
    code = result[1]
    if (code not in _FILE_CODES or result[2] != "1"
            or (code == "R" and (result[3] not in {"0", "1"} or result[4] != "0"))
            or (code != "R" and result[3:5] != ["1", "1"])):
        raise ValueError("The 999 outcome is inconsistent with a single-transaction submission.")
    if any(row[0] in {"AK2", "IK5"} for row in report.body):
        transaction = _one(report.body, "AK2", 3)
        outcome = _one(report.body, "IK5", 2)
        if (transaction[1:3] != ["837", outbound.control]
                or (len(transaction) > 3 and transaction[3] and transaction[3] != outbound.version)
                or outcome[1] != code or result[3] != "1"
                or report.body.index(transaction) >= report.body.index(outcome)):
            raise ValueError("The 999 transaction does not match the frozen submission or group outcome.")
    return _FILE_CODES[code]


def _hierarchy(body):
    levels = {}
    level = None
    loop = None
    for segment in body:
        if segment[0] == "HL":
            if len(segment) < 4:
                raise ValueError("The 277CA hierarchy is incomplete.")
            _, number, parent, level, *_ = segment
            parent_level = {"20": None, "21": "20", "19": "21", "PT": "19"}
            if (level not in parent_level or not number or number in levels
                    or (level == "20" and parent)
                    or (level != "20" and (parent not in levels or levels[parent][0] != parent_level[level]))):
                raise ValueError("The 277CA hierarchy is invalid.")
            loop = []
            levels[number] = (level, loop)
        elif segment[0] == "STC" and level not in {"21", "19", "PT"}:
            raise ValueError("The 277CA status has no receiver, provider or patient.")
        elif segment[0] == "SVC" and level != "PT":
            raise ValueError("The 277CA service line is outside a patient loop.")
        elif loop is not None:
            loop.append(segment)
    return levels.values()


def _action(segments, component, *, claim=False):
    statuses = [row for row in segments if row[0] == "STC"]
    actions = {row[3] for row in statuses if len(row) >= 4}
    codes = [row[1].split(component) for row in statuses if len(row) >= 4]
    if (not statuses or len(codes) != len(statuses) or actions not in ({"WQ"}, {"U"})
            or any(len(code) < 2 or not re.fullmatch(r"A[0-9A-Z]", code[0])
                   or not re.fullmatch(r"[0-9A-Z]{1,3}", code[1]) for code in codes)):
        raise ValueError("The 277CA contains missing or conflicting status actions.")
    # STC01, STC10 and STC11 can each carry a category with an explicit outcome.
    categories = {
        value.partition(component)[0]
        for row in statuses
        for value in (row[1], *row[10:12])
        if value
    }
    if (actions == {"WQ"} and categories & _REJECTION_CATEGORIES
            or actions == {"U"} and categories & _ADJUDICATION_ACCEPTANCE_CATEGORIES):
        raise ValueError("The 277CA status categories conflict with the reported action.")
    if actions == {"U"}:
        return "Rejected"
    if claim and not any(code[0] == "A2" for code in codes):
        raise ValueError("The 277CA does not confirm claim acceptance into adjudication.")
    return "Accepted"


def _billing_provider_matches(outbound, reported_provider):
    source = _one([row for row in outbound.body if row[:2] == ["NM1", "85"]], "NM1", 10)
    reported = _one([row for row in reported_provider if row[:2] == ["NM1", "85"]], "NM1", 10)
    kind, identifier = reported[8:10]
    if not identifier:
        return False
    if kind == "XX":
        return source[8:10] == [kind, identifier]
    if kind != "FI":
        return False
    # The acknowledgment can return the federal tax ID rather than the NPI.
    # Use only references in the outbound billing-provider name loop.
    after_name = outbound.body[outbound.body.index(source) + 1:]
    tax_refs = [
        row[2] for row in takewhile(lambda row: row[0] not in {"HL", "NM1"}, after_name)
        if len(row) >= 3 and row[0] == "REF" and row[1] in {"EI", "SY"}
    ]
    return tax_refs == [identifier]


def _check_claim_counts(segments, expected_counts):
    seen = set()
    for row in segments:
        if len(row) < 2 or row[0] != "QTY" or row[1] not in expected_counts:
            continue
        qualifier = row[1]
        if (qualifier in seen or len(row) < 3 or len(row[2]) > 15
                or not re.fullmatch(r"[0-9]+(?:\.0+)?", row[2])
                or int(row[2].partition(".")[0]) != expected_counts[qualifier]):
            raise ValueError("The 277CA claim quantities do not match the frozen submission and claim outcomes.")
        seen.add(qualifier)


def _claim_status(outbound, report):
    batch_ref = _one(outbound.body, "BHT", 4)[3]
    expected = [row[1] for row in outbound.body if row[0] == "CLM" and len(row) > 1]
    if not expected or len(expected) != len(set(expected)) or not batch_ref or not all(expected):
        raise ValueError("The frozen 837P claim references are missing or ambiguous.")
    _one(report.body, "BHT", 4)
    hierarchy = list(_hierarchy(report.body))
    receivers = [row for level, row in hierarchy if level == "21"]
    providers = [row for level, row in hierarchy if level == "19"]
    patients = [row for level, row in hierarchy if level == "PT"]
    if len(receivers) != 1 or sum(level == "20" for level, _ in hierarchy) != 1:
        raise ValueError("The 277CA receiver loop is missing or ambiguous.")
    receiver = receivers[0]
    if _one(receiver, "TRN", 3)[1:3] != ["2", batch_ref]:
        raise ValueError("The 277CA batch trace does not match the frozen submission.")
    receiver_rejected = _action(receiver, report.component) == "Rejected"
    if receiver_rejected and not providers and not patients:
        _check_claim_counts(receiver, {"90": 0, "AA": len(expected)})
        return "Rejected", "transaction", ()

    if len(providers) != 1:
        raise ValueError("The 277CA billing provider loop is missing or ambiguous.")
    provider = providers[0]
    if not _billing_provider_matches(outbound, provider):
        raise ValueError("The 277CA billing provider does not match the frozen submission.")
    provider_rejected = (
        any(row[0] == "STC" for row in provider) and _action(provider, report.component) == "Rejected"
    )
    if receiver_rejected or provider_rejected:
        if patients or not provider_rejected:
            raise ValueError("The 277CA rejection conflicts with lower-level results.")
        claims = {}
        rejected = len(expected)
        scope = "transaction" if receiver_rejected else "provider"
    else:
        claims = _claim_results(patients, report.component)
        if claims.keys() != set(expected):
            raise ValueError("The 277CA claim traces do not match the complete frozen submission.")
        rejected = sum(row.status == "Rejected" for row in claims.values())
        scope = "claim"

    accepted = len(expected) - rejected
    _check_claim_counts(receiver, {"90": accepted, "AA": rejected})
    _check_claim_counts(provider, {"QA": accepted, "QC": rejected})
    if not claims:
        return "Rejected", scope, ()
    ordered = tuple(claims[key] for key in expected)
    return ("Rejected" if rejected else "Accepted"), scope, ordered


def _claim_results(patients, component):
    claims = {}
    controls = Counter()
    for patient in patients:
        trace = None
        claim_segments = []
        service_line = False
        for segment in patient:
            if segment[0] == "TRN":
                if trace is not None:
                    _record_claim(claims, controls, trace, claim_segments, component, service_line=service_line)
                trace = segment
                claim_segments = []
                service_line = False
            elif trace is None and segment[0] in {"STC", "SVC"}:
                raise ValueError("The 277CA patient status or service line precedes its claim trace.")
            elif segment[0] == "SVC":
                service_line = True
            elif trace is not None and not service_line:
                claim_segments.append(segment)
        if trace is None:
            raise ValueError("The 277CA patient loop is missing a claim trace.")
        _record_claim(claims, controls, trace, claim_segments, component, service_line=service_line)
    for key, row in claims.items():
        if row.payer_control and controls[row.payer_control] > 1:
            claims[key] = ClaimResult(row.case, row.status, None)
    return claims


def _record_claim(claims, controls, trace, details, component, *, service_line):
    if len(trace) < 3 or trace[1] != "2" or not trace[2] or trace[2] in claims:
        raise ValueError("The 277CA claim trace is missing or duplicated.")
    status = _action(details, component, claim=True)
    # Loop 2220D identifies a service-line rejection that caused the claim to reject.
    if service_line and status == "Accepted":
        raise ValueError("The 277CA service-line rejection conflicts with claim acceptance.")
    control = None
    if status == "Accepted":
        # Count references before filtering. A claim with multiple 1K values
        # still makes each of those numbers ambiguous on another claim.
        refs = [(i, row) for i, row in enumerate(details) if row[:2] == ["REF", "1K"]]
        controls.update(row[2] for _, row in refs if len(row) >= 3)
        control = _payer_control(details, refs)
    claims[trace[2]] = ClaimResult(trace[2], status, control)


def _payer_control(details, refs):
    # Restrict display to simple alphanumeric values so no interchange separator
    # can become part of a number. Other formats stay in the original report.
    # X214 loop 2200D only. Never substitute a TRN, intermediary ID or line reference.
    if len(refs) != 1:
        return None
    position, row = refs[0]
    if (len(row) != 3 or not re.fullmatch(r"[A-Za-z0-9]{1,50}", row[2])
            or not any(seg[0] == "STC" for seg in details[:position])
            or any(seg[0] == "STC" for seg in details[position + 1:])):
        return None
    return row[2]


def check_saved_277ca_layout(raw_report: bytes, *, scope: str, claim_count: int):
    """Upgrade check only. Never use this to accept a report without the frozen submission."""
    report = _read_transaction(*_read_interchange(raw_report))
    if report.kind != "277" or report.usage != "T":
        raise ValueError("Expected a test 277CA.")
    patients = [rows for level, rows in _hierarchy(report.body) if level == "PT"]
    claims = _claim_results(patients, report.component)
    if scope == "claim":
        if not claims or len(claims) != claim_count:
            raise ValueError("The saved 277CA claim count is inconsistent.")
    elif scope not in {"transaction", "provider"} or claims:
        raise ValueError("The saved 277CA scope is inconsistent.")


def correlate_acknowledgment(outbound_837p: bytes, raw_report: bytes) -> Acknowledgment:
    """Match one returned interchange without exposing subscriber or claim identifiers."""
    return correlate_with_claims(outbound_837p, raw_report)[0]


def correlate_with_claims(outbound_837p: bytes, raw_report: bytes) -> tuple[Acknowledgment, tuple[ClaimResult, ...]]:
    """Only the authorized evidence reader needs the individual results."""
    if not raw_report or len(raw_report) > MAX_REPORT_BYTES:
        raise ValueError("The X12 report is empty or too large.")
    outbound_isa, outbound_contents, outbound_iea = _read_interchange(outbound_837p)
    outbound = _read_transaction(outbound_isa, outbound_contents, outbound_iea)
    if outbound.kind != "837" or outbound.usage != "T" or outbound.parties[1] != "04112":
        raise ValueError("The X12 evidence does not match the Colorado test trading partners.")
    digest = sha256(raw_report).hexdigest()
    report_isa, contents, iea = _read_interchange(raw_report)
    if contents[0][0] == "TA1":
        return _ta1_status(outbound_isa, report_isa, contents, iea, digest), ()
    report = _read_transaction(report_isa, contents, iea)
    if (report.usage != "T" or report.parties != outbound.parties[::-1]
            or [report_isa[6], report_isa[8]] != [outbound_isa[8], outbound_isa[6]]):
        raise ValueError("The X12 evidence does not match the Colorado test trading partners.")
    if report.kind == "999":
        return Acknowledgment("999", _file_status(outbound, report), "group", digest), ()
    if report.kind == "277":
        status, scope, claims = _claim_status(outbound, report)
        return Acknowledgment("277CA", status, scope, digest), claims
    raise ValueError("Supply a rejected TA1, a 999 or a 277CA acknowledgment.")
