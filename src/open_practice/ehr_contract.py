"""Canonical schema admission shared by the isolated EHR contract consumers."""

from functools import lru_cache
from hashlib import sha256
import json
from pathlib import Path
import re

VERSION = "1.0"


class EhrRefusal(ValueError):
    """Messages and validation details must stay out of errors."""

    def __init__(self, code="schema_invalid"):
        self.code = code
        super().__init__(code)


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
