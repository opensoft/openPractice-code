"""Closed transport input and stable public faults for the registry API."""

import re


class ApiFault(Exception):
    def __init__(self, status: int, code: str, *, conflict_fact_id: str | None = None):
        super().__init__(code)
        self.status = status
        self.code = code
        self.conflict_fact_id = conflict_fact_id


def request_payload(body, mimetype: str) -> dict:
    if (
        mimetype != "application/json"
        or not isinstance(body, dict)
        or set(body) != {"request"}
        or not isinstance(body["request"], dict)
    ):
        raise ApiFault(400, "invalid_request")
    return body["request"]


def closed_fields(payload, required: set[str], optional=()) -> None:
    if not isinstance(payload, dict):
        raise ApiFault(400, "invalid_request")
    keys = set(payload)
    if not required <= keys or keys - required - set(optional):
        raise ApiFault(400, "invalid_request")


def opaque_id(value) -> str:
    if not isinstance(value, str) or re.fullmatch(r"[A-Za-z0-9_.:-]{1,140}", value) is None:
        raise ApiFault(400, "invalid_request")
    return value
