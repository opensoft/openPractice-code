"""Opaque authenticated search handles and domain-separated fingerprints."""

import base64
import hashlib
import hmac
import json

from cryptography.fernet import Fernet, InvalidToken

from .transport import ApiFault


def canonical_json(value) -> bytes:
    return json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
    ).encode("utf-8")


class RegistryTokens:
    def __init__(self, secret: bytes):
        if len(secret) != 32:
            raise ValueError("Registry handle key is invalid.")
        self.secret = secret
        self.cipher = Fernet(base64.urlsafe_b64encode(self._key("handle")))

    def _key(self, label: str) -> bytes:
        return hmac.digest(self.secret, ("openpractice-registry:" + label).encode(), "sha256")

    def seal(self, purpose: str, scope: list, content: dict) -> str:
        body = canonical_json({"purpose": purpose, "scope": scope, "content": content})
        return self.cipher.encrypt(body).decode("ascii")

    def open(self, token, purpose: str, scope: list) -> dict:
        try:
            if not isinstance(token, str) or len(token) > 8192:
                raise TypeError
            body = json.loads(self.cipher.decrypt(token.encode("ascii"), ttl=300))
            if body["purpose"] == purpose and body["scope"] == scope:
                return body["content"]
        except (InvalidToken, ValueError, TypeError, KeyError):
            pass
        raise ApiFault(409, "refresh_search")

    def fingerprint(self, purpose: str, data) -> str:
        return hmac.digest(self._key(purpose), canonical_json(data), hashlib.sha256).hex()