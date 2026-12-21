"""Host-side Keycloak mapping for the isolated portal. No guest or HTTP entry point."""

from dataclasses import dataclass, field
from hashlib import sha256
import json
import re


@dataclass(frozen=True, slots=True)
class Principal:
    """Only the host keeps this value. It confers no account or practice grant."""

    issuer: str
    client: str
    actor: str = field(repr=False)


@dataclass(frozen=True, slots=True)
class Keycloak:
    issuer: str
    client: str

    def __post_init__(self):
        if not self.issuer or not self.client:
            raise ValueError("Configure the Keycloak issuer and client.")

    def exchange(self, config, flow, code, *, callback=None) -> Principal:
        """After the host consumes browser-bound state, reuse the staff OIDC verifier."""
        from open_practice.frappe_keycloak import CALLBACK, _claims

        _, issuer, client, _ = config
        if (issuer, client) != (self.issuer, self.client):
            raise PermissionError("Unexpected Keycloak configuration.")
        claims = _claims(config, flow, code, callback=callback or CALLBACK)
        return self._verified_subject(claims["sub"])

    def _verified_subject(self, subject: str) -> Principal:
        # Same issuer + subject index as the existing staff identity table.
        if not isinstance(subject, str) or not re.fullmatch(r"[!-~]{1,140}", subject):
            raise PermissionError("Invalid Keycloak subject.")
        pair = json.dumps([self.issuer, subject], separators=(",", ":"))
        return Principal(self.issuer, self.client, sha256(pair.encode()).hexdigest())

    def actor(self, principal: Principal) -> str:
        if not (isinstance(principal, Principal)
                and (principal.issuer, principal.client) == (self.issuer, self.client)
                and isinstance(principal.actor, str) and re.fullmatch("[0-9a-f]{64}", principal.actor)):
            raise PermissionError("A current Keycloak identity is required.")
        return principal.actor

    def accounts(self, store, principal: Principal):
        """A named person can select only accounts independently granted by the practice."""
        return store.sign_in(self.actor(principal), verified=True)
