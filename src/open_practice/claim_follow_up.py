"""Staff work for a submitted claim. A request is never a replacement or void transaction."""

from dataclasses import dataclass
from hashlib import sha256
import re
from uuid import uuid4

from .registry.context import RegistryAccessDenied
from .registry.tokens import canonical_json


@dataclass(frozen=True)
class Submission:
    batch: str
    outbound: str
    evidence: str

    @classmethod
    def recorded(cls, batch, outbound, snapshot, reference):
        if (not all(isinstance(v, str) and v.strip() for v in (batch, outbound, snapshot, reference))
                or not re.fullmatch("[a-f0-9]{64}", outbound)):
            raise RegistryAccessDenied()
        # Keep the restricted snapshot pointer and transmission reference off the queue.
        digest = sha256(canonical_json([batch, outbound, snapshot, reference])).hexdigest()
        return cls(batch, outbound, digest)


def verify_request(request, work, submission):
    if (not request or not work or not submission
            or request["batch"] != submission.batch or request["outbound"] != submission.outbound
            or request["evidence"] != submission.evidence
            or request["work_id"] != work["id"] or request["event"] != work["event"]
            or request["charge"] != work["charge"] or request["owner"] != work["owner"]
            or request["action"] != work["decision"] or request["requested_at"] != work["decided"]
            or request["action"] not in ("correct", "void")):
        raise RegistryAccessDenied()


def request_review(store, scope, link_id, work, action, submission, now):
    """Run inside the journal's single writer transaction, including on retry."""
    key = work["charge"]
    saved = store.follow_up(scope, key)
    if work["decision"]:
        verify_request(saved, work, submission)
        if saved["action"] != action or saved["link_id"] != link_id:
            raise RegistryAccessDenied()
        return
    if saved or not submission:
        raise RegistryAccessDenied()
    store.choose(scope, work["id"], work["owner"], action, now)
    store.add_follow_up({
        "id": str(uuid4()), "work_id": work["id"], "event": work["event"], "link_id": link_id,
        "scope": scope, "charge": key, "owner": work["owner"], "action": action, "requested_at": now,
        "batch": submission.batch, "outbound": submission.outbound, "evidence": submission.evidence,
    })
