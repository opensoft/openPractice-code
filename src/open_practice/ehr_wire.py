"""Clinical-facts transport, mirrored in both applications for independent installs.

Use a distinct random secret for each ordered peer pair. Transport must be private
and encrypted outside loopback. Provision the link and authorization callback
from trusted server-side state, never from the incoming envelope.
"""
from dataclasses import dataclass, field
from functools import lru_cache
from hashlib import sha256
from hmac import compare_digest, digest
import json
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Callable
from uuid import UUID

from jsonschema import Draft202012Validator, FormatChecker

CONTRACT = "openpractice-ehr-clinical-facts"
PINS = {
    "1.0": "9ae9648bd803f3bae6ee04fc0123409b741b8466a9a013f19d4dd91def07900d",
    "2.0": "716d24015cb1a25455241f54681435ee1b79bad0bc028c3438e1710b4317da73",
}
RETRACT = "clinical_fact.entered_in_error"
CORRECT = "clinical_fact.corrected"
FINAL = "encounter.documentation_final"
LIMIT = 1024 * 1024


class Refused(ValueError):
    """Only these fixed codes may cross the service boundary."""


def encode(value):
    return json.dumps(value, sort_keys=True, allow_nan=False, separators=(",", ":")).encode()


def _unique(pairs):
    if len(dict(pairs)) != len(pairs):
        raise Refused("schema_invalid")
    return dict(pairs)


def _number(token):
    # Reject overflow and lossy conversion before schema validation.
    try:
        exact = Decimal(token)
        number = float(token)
        decoded = Decimal(str(number))
        if decoded.is_finite() and exact.compare(decoded).is_zero():
            return number
    except InvalidOperation:
        pass
    raise Refused("schema_invalid")


def _invalid(_):
    raise Refused("schema_invalid")


def pinned_schema(filename, expected):
    path = Path(__file__).with_name("ehr_contracts") / filename
    try:
        raw = path.read_bytes()
    except OSError:
        raise Refused("schema_invalid") from None
    if sha256(raw).hexdigest() != expected:
        raise Refused("schema_invalid")
    return json.loads(raw)


@lru_cache(maxsize=2)
def validator(version):
    if version not in PINS:
        raise Refused("schema_invalid")
    schema = pinned_schema(f"{CONTRACT}-{version}.schema.json", PINS[version])
    formats = FormatChecker()
    if not {"date-time", "uuid"}.issubset(formats.checkers):
        raise RuntimeError("clinical-facts format checkers unavailable")
    return Draft202012Validator(schema, format_checker=formats)


@dataclass(frozen=True, repr=False)
class Channel:
    tenant: str
    chart: str
    practice: str
    link: str
    chart_patient: str
    subscriber: str
    key: bytes = field(repr=False)
    # Returns active, revoked or superseded only with current billing entitlement.
    authorize: Callable[[], str]
    version: str = "1.0"
    pin: str = PINS["1.0"]

    def __post_init__(self):
        object.__setattr__(self, "link", str(UUID(self.link)))
        if not all(s.strip() for s in (self.tenant, self.chart, self.practice,
                                      self.chart_patient, self.subscriber)) or self.chart == self.practice:
            raise Refused("invalid_scope")
        if not isinstance(self.key, bytes) or len(self.key) < 32:
            raise Refused("invalid_binding")
        if self.version not in PINS or self.pin != PINS[self.version]:
            raise Refused("schema_invalid")
        validator(self.version)

    @property
    def subject(self):
        return {"ehr_patient": {"issuer": self.chart, "namespace": "openchart", "value": self.chart_patient},
                "openpractice_patient": {"issuer": self.practice, "namespace": "openpractice", "value": self.subscriber}}

    @property
    def scope(self):
        # Stable across schema upgrades and key rotation.
        return sha256(encode([self.tenant, self.chart, self.practice, self.link, self.subject])).hexdigest()

    def require(self, kind):
        state = self.authorize()
        if state == "active" or (kind == RETRACT and state in ("revoked", "superseded")):
            return
        raise Refused("not_authorized")

    def validate(self, message):
        if not isinstance(message, dict) or not validator(self.version).is_valid(message):
            raise Refused("schema_invalid")
        if (message["issuer"], message["link_id"], message["subject"]) != (self.chart, self.link, self.subject):
            raise Refused("not_authorized")
        self.require(message["message_type"])

    def _mac(self, route, body):
        # Direction, selected schema, purpose and response correlation are outside the closed envelope.
        metadata = encode([CONTRACT, self.version, self.pin, self.scope, "billing", route])
        return digest(self.key, metadata + b"\n" + body, "sha256").hex().encode()

    def pack(self, route, message):
        body = encode(message)
        if len(body) > LIMIT:
            raise Refused("message_too_large")
        return self._mac(route, body) + b"\n" + body

    def unpack(self, route, packet):
        if not isinstance(packet, bytes) or len(packet) > LIMIT + 65:
            raise Refused("schema_invalid")
        tag, _, body = packet.partition(b"\n")
        if not compare_digest(self._mac(route, body), tag):
            raise Refused("invalid_binding")
        try:
            return json.loads(body.decode("utf-8"), object_pairs_hook=_unique, parse_constant=_invalid,
                              parse_float=_number)
        except (ValueError, RecursionError):
            raise Refused("schema_invalid") from None


def pointer(kind, item):
    return {"resource_type": kind, "id": item["id"], "version": item["version"]}


def identity(ref):
    if type(ref["version"]) is not int:
        raise Refused("schema_invalid")
    return ref["resource_type"], ref["id"], ref["version"]


def predecessors(new, old):
    # A correction must name the exact prior version of each changed fact.
    current = {identity(p)[:2]: p["version"] for p in new}
    prior = {identity(p)[:2]: p["version"] for p in old}
    if (not prior or len(current) != len(new) or len(prior) != len(old)
            or current.keys() != prior.keys() or any(current[k] <= prior[k] for k in prior)):
        raise Refused("invalid_predecessor")


def facts(payload, encounter_id):
    encounter = payload.get("encounter") or {}
    final = payload.get("documentation_final") or {}
    if (payload.get("result") != "facts" or encounter.get("id") != encounter_id
            or encounter.get("status") != "finished" or final.get("final") is not True
            or not final.get("signer_ref", "").strip() or not final.get("signed_at")):
        raise Refused("documentation_not_final")
    refs = [pointer("Encounter", encounter)]
    for kind, group in (("Condition", "conditions"), ("Procedure", "procedures")):
        for row in payload.get(group, []):
            if row["encounter_ref"] != encounter_id:
                raise Refused("invalid_scope")
            ref = pointer(kind, row)
            if "supersedes" in row:
                predecessors([ref], [row["supersedes"]])
            refs.append(ref)
    if len({identity(ref)[:2] for ref in refs}) != len(refs):
        raise Refused("ambiguous_fact")
    return refs


def billing_endpoint(handler):
    """WSGI transport for one configured peer. Expose only behind private TLS."""
    def application(environ, start_response):
        headers = [("Cache-Control", "no-store"), ("Content-Type", "application/octet-stream")]
        try:
            if environ.get("REQUEST_METHOD") != "POST" or environ.get("PATH_INFO") != "/billing":
                raise Refused("invalid_request")
            length = int(environ.get("CONTENT_LENGTH", "0"))
            if not 0 < length <= LIMIT + 65:
                raise Refused("invalid_request")
            body = environ["wsgi.input"].read(length)
            if len(body) != length:
                raise Refused("invalid_request")
            response = handler(body)
        except (ValueError, RecursionError):
            start_response("403 Forbidden", headers)
            return [b"refused"]
        start_response("200 OK", headers)
        return [response]

    return application
