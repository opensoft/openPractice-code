"""EB-15. Bind accepted corrections to submitted evidence without storing clinical values."""

from datetime import datetime, timezone
import json

from .ehr_history import fingerprint
from .ehr_wire import identity
from .registry.context import RegistryAccessDenied


def index_correction(db, scope, issuer, event, digest, payload):
    """The receiver has validated the entire predecessor set and inserted the receipt."""
    replacements = {identity(ref)[:2]: fingerprint(identity(ref)) for ref in payload["resource_refs"]}
    for ref in payload["supersedes"]:
        prior = identity(ref)
        db.execute("INSERT INTO correction_targets VALUES(?,?,?,?,?,?)",
                   (scope, fingerprint(prior), issuer, event, replacements[prior[:2]], digest))


WITHDRAWALS = ("withdrawn", "entered_in_error")


def withdrawal_refs(payload):
    """The legacy supersedes list applies only to a neutral withdrawal."""
    extras = payload.get("supersedes", []) if payload["retraction_reason"] == "withdrawn" else []
    return tuple({identity(ref): ref for ref in payload["resource_refs"] + extras}.values())


def index_withdrawal(db, scope, issuer, event, digest, payload, accepted):
    """Only an exact known fact can be linked to an existing submission."""
    reason = payload["retraction_reason"]
    if reason not in WITHDRAWALS:
        raise RegistryAccessDenied()
    for ref in withdrawal_refs(payload):
        pointer = fingerprint(identity(ref))
        proof = fingerprint([scope, issuer, pointer, event, digest, accepted, reason])
        db.execute("""INSERT INTO withdrawal_targets(scope,ref,issuer,event,digest,reason,proof)
                      SELECT scope,ref,?,?,?,?,? FROM fact_history
                      WHERE scope=? AND ref=? AND withdrawn=1""",
                   (issuer, event, digest, reason, proof, scope, pointer))


def _withdrawals(db, peer, revision):
    # Keep the identity after reply retirement. Never infer actionable work from a hold alone.
    issuer = fingerprint([peer.tenant, peer.chart])
    rows = db.execute(
        """SELECT h.ref,t.event,t.digest,r.accepted,t.reason,t.proof,r.outcome
           FROM evidence e
           JOIN fact_history h ON h.scope=e.scope AND h.ref=e.ref AND h.withdrawn=1
           LEFT JOIN withdrawal_targets t ON t.scope=h.scope AND t.ref=h.ref AND t.issuer=?
           LEFT JOIN receipts r ON r.issuer=t.issuer AND r.event=t.event AND r.content=t.digest
           WHERE e.scope=? AND e.revision=?
           ORDER BY h.ref,t.event""", (issuer, peer.scope, revision),
    ).fetchall()
    result = []
    for ref, event, digest, accepted, reason, proof, outcome in rows:
        if (not accepted or reason not in WITHDRAWALS
                or proof != fingerprint([peer.scope, issuer, ref, event, digest, accepted, reason])):
            raise RegistryAccessDenied()
        if not isinstance(outcome, str):
            raise RegistryAccessDenied()
        reply = json.loads(outcome)
        if not isinstance(reply, dict):
            raise RegistryAccessDenied()
        if reply != {"action": "outcome_retired"} and (
                reply.get("action") != "review_withdrawal" or reply.get("reason") != reason):
            raise RegistryAccessDenied()
        result.append((proof, reason))
    return result


def _sources(db, peer, revision):
    # A hold or a changed read alone can never authorize a correction request.
    args = (peer.scope, revision)
    if db.execute("""SELECT 1 FROM evidence e JOIN fact_history h ON h.scope=e.scope AND h.ref=e.ref
                     LEFT JOIN fact_history n ON n.scope=h.scope AND n.previous=h.ref
                     WHERE e.scope=? AND e.revision=? AND (h.withdrawn=1 OR n.withdrawn=1) LIMIT 1""", args).fetchone():
        return []
    return db.execute(
        """SELECT t.ref,t.successor,t.event,t.digest,r.accepted
           FROM evidence e
           JOIN correction_targets t ON t.scope=e.scope AND t.ref=e.ref
           JOIN receipts r ON r.issuer=t.issuer AND r.event=t.event AND r.content=t.digest
           JOIN fact_history h ON h.scope=t.scope AND h.ref=t.ref AND h.retired=1
           JOIN fact_history n ON n.scope=h.scope AND n.previous=h.ref AND n.ref=t.successor
           WHERE e.scope=? AND e.revision=? AND t.issuer=?
           ORDER BY t.ref,t.event""",
        (*args, fingerprint([peer.tenant, peer.chart])),
    ).fetchall()


def requested_cases(db, receipt, user):
    """Use the frozen batch to resolve hashes back to case names, never a client list."""
    return {row[0] for row in db.execute(
        "SELECT charge FROM correction_requests WHERE submission=? AND login=?",
        (fingerprint(receipt.batch), fingerprint(user)),
    )}


def _proof(key, binding, token, requested, action, reason):
    # Preserve the original signed-correction digest and bind both withdrawal choices.
    fields = [key, binding, token, requested]
    if reason != "corrected":
        fields.extend((action, reason))
    return fingerprint(fields)


def _saved(existing, key, binding, choice):
    token, proof, requested = existing[3:]
    if choice is None:
        action, reason = "correct", "corrected"
    else:
        action, reason = choice[:2]
        if reason not in WITHDRAWALS or action not in ("correct", "void"):
            raise RegistryAccessDenied()
    try:
        stamp = datetime.fromisoformat(requested)
        valid = (stamp.tzinfo == timezone.utc and stamp.isoformat() == requested
                 and len(token) == 64 and bytes.fromhex(token).hex() == token)
    except (ValueError, TypeError):
        valid = False
    if tuple(existing[:3]) != binding or not valid or proof != _proof(key, binding, token, requested, action, reason):
        raise RegistryAccessDenied()
    return token, requested, action, reason


def _withdrawal_token(key, binding, peer, revision, basis):
    return fingerprint([key, binding, peer.scope, revision, "withdrawal", basis])


def _verify_basis(db, peer, revision, key, binding, token, encoded):
    # New events must not replace the evidence on which the original decision relied.
    basis = json.loads(encoded)
    if (not isinstance(basis, list) or not basis or not all(isinstance(item, str) for item in basis)
            or token != _withdrawal_token(key, binding, peer, revision, basis)):
        raise RegistryAccessDenied()
    verified = {proof for proof, _ in _withdrawals(db, peer, revision)}
    if not verified.issuperset(basis):
        raise RegistryAccessDenied()


def _pending(db, peer, case, key, binding, withdrawal_only):
    rows = _withdrawals(db, peer, case.chart_revision)
    if rows:
        reason = "withdrawn" if any(row[-1] == "withdrawn" for row in rows) else "entered_in_error"
        basis = [proof for proof, _ in rows]
        return _withdrawal_token(key, binding, peer, case.chart_revision, basis), reason, basis
    if withdrawal_only:
        raise RegistryAccessDenied()
    sources = _sources(db, peer, case.chart_revision)
    if not sources:
        return None, None, None
    return fingerprint([key, binding, peer.scope, case.chart_revision, sources]), "corrected", None


def _record(db, key, binding, token, action, reason, basis):
    requested = datetime.now(timezone.utc).isoformat()
    proof = _proof(key, binding, token, requested, action, reason)
    db.execute("INSERT INTO correction_requests VALUES(?,?,?,?,?,?,?,?)",
               (*key, *binding, token, proof, requested))
    if reason in WITHDRAWALS:
        db.execute("INSERT INTO withdrawal_choices VALUES(?,?,?,?,?)", (*key, action, reason, json.dumps(basis)))
    return requested


def correction_work(db, peer, case, receipt, user, actor, *, work_id=None, action=None, withdrawal_only=False):
    """One staff request per submitted case. The caller locks the verified upload and peer."""
    key = fingerprint(receipt.batch), fingerprint(case.name)
    owner = fingerprint([actor.practice_id, actor.office_id, actor.roster_id, actor.party_id])
    binding = (fingerprint(user), owner, receipt.evidence)
    existing = db.execute(
        """SELECT login,actor,upload_digest,work,proof,requested FROM correction_requests
           WHERE submission=? AND charge=?""", key,
    ).fetchone()
    choice = db.execute(
        "SELECT choice,reason,basis FROM withdrawal_choices WHERE submission=? AND charge=?", key,
    ).fetchone()
    if existing:
        token, requested, decision, reason = _saved(existing, key, binding, choice)
        if choice:
            _verify_basis(db, peer, case.chart_revision, key, binding, token, choice[2])
    else:
        if choice:
            raise RegistryAccessDenied()
        token, reason, basis = _pending(db, peer, case, key, binding, withdrawal_only)
        if token is None:
            if work_id is not None or action is not None:
                raise RegistryAccessDenied()
            return None
        requested = decision = None
    if withdrawal_only and reason not in WITHDRAWALS:
        raise RegistryAccessDenied()
    options = ["correct", "void"] if reason in WITHDRAWALS else ["correct"]
    if work_id is not None or action is not None:
        if action not in options or work_id != token or (decision and action != decision):
            raise RegistryAccessDenied()
        if not existing:
            requested = _record(db, key, binding, token, action, reason, basis)
            decision = action
    return dict(id=token, kind="review" if reason in WITHDRAWALS else "correction", reason=reason,
                decision=decision, actions=[] if requested else options, requested_at=requested)
