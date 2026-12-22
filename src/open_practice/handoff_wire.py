"""Opt-in handoff envelope shared by independent installations."""
from functools import lru_cache
from hashlib import sha256
from hmac import compare_digest, digest
import json
from pathlib import Path

from jsonschema import Draft202012Validator

from .ehr_admission import check
from .ehr_wire import encode

STATUS = "openpractice-ehr-documentation-status"
PIN = "173ae7bdb56fca3a15e9a6bf4f5807417e8071158ac8ec0ef00301d2ac1cbe6d"
LINK_PIN = "82d87592de7101a5aa0ac4a4c926a4c5ebced906f48508ca4961685905f600a3"
ROLE = "OC Patient Link Integration"


@lru_cache(maxsize=1)
def validator():
    raw = (Path(__file__).parent / "ehr_contracts" / (STATUS + "-1.0.schema.json")).read_bytes()
    check(sha256(raw).hexdigest() == PIN)
    return Draft202012Validator(json.loads(raw))


def pack(cfg, direction, nonce, message):
    check(cfg.get("handoff_enabled") is True and cfg.get("patient_link_pin") == LINK_PIN)
    key = bytes.fromhex(cfg["link_key"])
    check(len(key) >= 32 and key != bytes.fromhex(cfg["transport_key"]))
    context = [cfg["tenant"], cfg["practice"], cfg["chart"], "handoff", "1.0", LINK_PIN, direction, nonce]
    body = encode(message)
    signature = digest(key, encode(context) + b"\n" + body, "sha256")
    return signature.hex().encode() + b"\n" + body


def unpack(cfg, direction, nonce, packet):
    check(len(packet) <= 65536 and packet[64:65] == b"\n")
    value = json.loads(packet[65:])
    check(compare_digest(pack(cfg, direction, nonce, value), packet))
    return value
