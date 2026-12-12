"""Canonical schema admission shared by the isolated EHR contract consumers."""

from functools import lru_cache
from hashlib import sha256
import json
import logging
from pathlib import Path
import re

VERSION = "1.0"
_REFUSALS = frozenset({
    "schema_invalid", "unsupported_major_version", "version_content_conflict",
    "link_revoked", "link_superseded", "link_unknown", "unauthorized", "permission_denied",
})
_LOG = logging.getLogger(__name__)


class EhrRefusal(ValueError):
    """Messages and validation details must stay out of errors."""

    def __init__(self, code="schema_invalid"):
        self.code = code if type(code) is str and code in _REFUSALS else "schema_invalid"
        super().__init__(self.code)


def call_peer(method, *args, **kwargs):
    """Preserve timeout and retry behavior without carrying peer text into a traceback."""
    try:
        return method(*args, **kwargs)
    except TimeoutError:
        failure = TimeoutError("EHR request timed out.")
    except OSError:
        failure = OSError("EHR request failed.")
    except (json.JSONDecodeError, UnicodeError):
        failure = EhrRefusal()
    # Raise outside the handler. Even the exception context must not include the response.
    raise failure


def require_uuid(value):
    if not isinstance(value, str) or not re.fullmatch(
        r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}", value,
    ):
        raise EhrRefusal()


def log_rejection(message_id, link_id, reason):
    """The transport authenticates the route before reporting a rejection."""
    require_uuid(message_id)
    require_uuid(link_id)
    _LOG.warning(json.dumps({
        "message_id": message_id, "link_id": link_id, "reject_reason": EhrRefusal(reason).code,
    }))


def require_version(version):
    if version == VERSION:
        return
    if isinstance(version, str) and re.fullmatch(r"(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)", version):
        if version.partition(".")[0] != "1":
            raise EhrRefusal("unsupported_major_version")
    raise EhrRefusal()


@lru_cache(maxsize=2)
def _validator(source):
    try:
        from jsonschema import Draft202012Validator
    except ImportError:
        raise EhrRefusal() from None
    checker = Draft202012Validator.FORMAT_CHECKER
    if not {"date", "date-time", "uuid"} <= checker.checkers.keys():
        raise EhrRefusal()
    return Draft202012Validator(json.loads(source), format_checker=checker)


def load_validator(schema_path, digest):
    try:
        source = Path(schema_path).read_bytes()
    except (OSError, TypeError, ValueError):
        raise EhrRefusal() from None
    if sha256(source).hexdigest() != digest:
        raise EhrRefusal()
    return _validator(source)
