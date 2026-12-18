"""Split the submission's ordered X12 elements and render the stored v1 format."""

import json
import re

from claimlab import x837p


FORMAT_V1 = {"version": 1, "encoding": "ascii", "separator": "*", "terminator": "~"}
CONTROL_SEGMENTS = {"ISA", "GS", "ST", "BHT", "HL", "LX", "SE", "GE", "IEA"}
REDACTED_ELEMENTS = {"CLM": {0, 2}, "SV1": {0, 2, 3, 4}}


def _visible_v1(fields):
    if not isinstance(fields, list) or not fields or not isinstance(fields[0], str):
        raise ValueError("Invalid frozen 837P segment.")
    tag = fields[0]
    if not re.fullmatch(r"[A-Z][A-Z0-9]{1,2}", tag):
        raise ValueError("Invalid frozen 837P segment.")
    if tag in CONTROL_SEGMENTS:
        return range(len(fields))
    return REDACTED_ELEMENTS.get(tag, {0})


# Keep frozen snapshots and filing envelopes readable under the same depth
# limit on every Python runtime, independent of the JSON decoder's recursion.
_MAX_FROZEN_DEPTH = 64


def _check_frozen_depth(value, remaining=_MAX_FROZEN_DEPTH):
    if isinstance(value, dict):
        children = value.values()
    elif isinstance(value, list):
        children = value
    else:
        return
    if remaining == 0:
        raise ValueError("Invalid frozen record.")
    for child in children:
        _check_frozen_depth(child, remaining - 1)


def load_frozen_json(raw):
    """Reject ambiguous records before any duplicate field can disappear."""
    def unique_fields(pairs):
        record = dict(pairs)
        if len(record) != len(pairs):
            raise ValueError("Duplicate frozen field.")
        return record

    try:
        record = json.loads(raw, object_pairs_hook=unique_fields)
        _check_frozen_depth(record)
        return record
    except (RecursionError, TypeError, ValueError):
        raise ValueError("Invalid frozen record.") from None


def freeze_837p(data, *, control_number, now):
    redacted = []
    protected = {}
    for index, segment in enumerate(x837p.build_segments(data, ctrl=control_number, test=True, now=now)):
        fields = segment.removesuffix("~").split("*")
        visible_positions = _visible_v1(fields)
        redacted.append([field if pos in visible_positions else None for pos, field in enumerate(fields)])
        concealed = [field for pos, field in enumerate(fields) if pos not in visible_positions]
        if concealed:
            protected[str(index)] = concealed
    return {**FORMAT_V1, "segments": redacted}, protected


def _restore_v1(fields, protected):
    # The outbound digest alone cannot detect a value moved to the redacted record.
    visible = _visible_v1(fields)
    if not isinstance(protected, list) or fields.count(None) != len(protected):
        raise ValueError("The billing and PHI snapshots do not match.")
    values = iter(protected)
    elements = []
    for pos, field in enumerate(fields):
        if (field is not None) != (pos in visible):
            raise ValueError("Invalid frozen 837P redaction.")
        value = field if pos in visible else next(values)
        if not isinstance(value, str) or FORMAT_V1["separator"] in value or FORMAT_V1["terminator"] in value:
            raise ValueError("Invalid frozen 837P element.")
        elements.append(value)
    return FORMAT_V1["separator"].join(elements)


def render_frozen_837p(billing, phi, *, metadata_keys=()):
    # Keep v1 independent of the current exporter so old submissions remain reproducible.
    if (not isinstance(billing, dict) or type(billing.get("version")) is not int
            or {key: billing.get(key) for key in FORMAT_V1} != FORMAT_V1):
        raise ValueError("Unsupported frozen 837P format.")
    if billing.keys() - FORMAT_V1.keys() - {"segments"} - set(metadata_keys):
        raise ValueError("Unexpected frozen billing fields.")
    rows = billing.get("segments")
    if not isinstance(rows, list) or not rows or not isinstance(phi, dict):
        raise ValueError("Invalid frozen 837P records.")
    segments = []
    used = set()
    for index, fields in enumerate(rows):
        key = str(index)
        protected = phi.get(key, [])
        segments.append(_restore_v1(fields, protected))
        if protected:
            used.add(key)
    if used != set(phi):
        raise ValueError("The billing and PHI snapshots do not match.")
    return (billing["terminator"].join(segments) + billing["terminator"]).encode(billing["encoding"])


def submitted_diagnoses(outbound, case_name):
    """Read the one claim's diagnosis block from a verified, released v1 file."""
    segments = x837p.parse(outbound.decode("ascii"))
    matches = [i for i, row in enumerate(segments) if row[:2] == ["CLM", case_name]]
    if len(matches) != 1:
        raise ValueError("The submission must include this billing case exactly once.")
    blocks = []
    for row in segments[matches[0] + 1:]:
        if row[0] in ("CLM", "HL", "SE"):
            break
        if row[0] == "HI":
            blocks.append(row[1:])
    if len(blocks) != 1 or not 1 <= len(blocks[0]) <= 12:
        raise ValueError("The claim has no unique diagnosis block.")
    diagnoses = []
    for rank, value in enumerate(blocks[0]):
        qualifier, _, code = value.partition(":")
        if qualifier != ("ABK" if rank == 0 else "ABF") or not re.fullmatch(r"[A-Z][0-9][A-Z0-9]{1,5}", code):
            raise ValueError("Invalid diagnosis in the submitted claim.")
        diagnoses.append(code if len(code) == 3 else code[:3] + "." + code[3:])
    return diagnoses
