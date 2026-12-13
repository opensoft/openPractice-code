"""EB-15. Bind accepted corrections to submitted evidence without storing clinical values."""

from datetime import datetime, timezone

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


def index_withdrawal(db, scope, issuer, event, digest, payload):
    """Only an exact known fact can be linked to an existing submission."""
    reason = payload["retraction_reason"]
    if reason not in WITHDRAWALS:
        raise RegistryAccessDenied()
    for ref in withdrawal_refs(payload):
        db.execute("""INSERT INTO withdrawal_targets(scope,ref,issuer,event,digest,reason)
                      SELECT scope,ref,?,?,?,? FROM fact_history
                      WHERE scope=? AND ref=? AND withdrawn=1""",
                   (issuer, event, digest, reason, scope, fingerprint(identity(ref))))


def _withdrawals(db, peer, revision):
    # Keep the identity after reply retirement. Never infer actionable work from a hold alone.
    rows = db.execute(
        """SELECT h.ref,t.event,t.digest,r.accepted,t.reason
           FROM evidence e
           JOIN fact_history h ON h.scope=e.scope AND h.ref=e.ref AND h.withdrawn=1
           LEFT JOIN withdrawal_targets t ON t.scope=h.scope AND t.ref=h.ref AND t.issuer=?
           LEFT JOIN receipts r ON r.issuer=t.issuer AND r.event=t.event AND r.content=t.digest
           WHERE e.scope=? AND e.revision=?
           ORDER BY h.ref,t.event""", (fingerprint([peer.tenant, peer.chart]), peer.scope, revision),
    ).fetchall()
    if any(not accepted or reason not in WITHDRAWALS for _, _, _, accepted, reason in rows):
        raise RegistryAccessDenied()
    return rows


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


def _saved(existing, key, binding):
    token, proof, requested, action, reason = existing[3:]
    if action is None and reason is None:
        action, reason = "correct", "corrected"
    elif reason not in WITHDRAWALS or action not in ("correct", "void"):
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


def _pending(db, peer, case, key, binding):
    rows = _withdrawals(db, peer, case.chart_revision)
    if rows:
        reason = "withdrawn" if any(row[-1] == "withdrawn" for row in rows) else "entered_in_error"
        sources = ["withdrawal", rows]
    else:
        reason = "corrected"
        sources = _sources(db, peer, case.chart_revision)
        if not sources:
            return None, None
    return fingerprint([key, binding, peer.scope, case.chart_revision, sources]), reason


def _record(db, key, binding, token, action, reason):
    requested = datetime.now(timezone.utc).isoformat()
    proof = _proof(key, binding, token, requested, action, reason)
    db.execute("INSERT INTO correction_requests VALUES(?,?,?,?,?,?,?,?)",
               (*key, *binding, token, proof, requested))
    if reason in WITHDRAWALS:
        db.execute("INSERT INTO withdrawal_choices VALUES(?,?,?,?)", (*key, action, reason))
    return requested


def correction_work(db, peer, case, receipt, user, actor, *, work_id=None, action=None):
    """One staff request per submitted case. The caller locks the verified upload and peer."""
    key = fingerprint(receipt.batch), fingerprint(case.name)
    owner = fingerprint([actor.practice_id, actor.office_id, actor.roster_id, actor.party_id])
    binding = (fingerprint(user), owner, receipt.evidence)
    existing = db.execute(
        """SELECT c.login,c.actor,c.upload_digest,c.work,c.proof,c.requested,w.choice,w.reason
           FROM correction_requests c
           LEFT JOIN withdrawal_choices w ON w.submission=c.submission AND w.charge=c.charge
           WHERE c.submission=? AND c.charge=?""", key,
    ).fetchone()
    if existing:
        token, requested, decision, reason = _saved(existing, key, binding)
    else:
        token, reason = _pending(db, peer, case, key, binding)
        if token is None:
            if work_id is not None or action is not None:
                raise RegistryAccessDenied()
            return None
        requested = decision = None
    options = ["correct", "void"] if reason in WITHDRAWALS else ["correct"]
    if work_id is not None or action is not None:
        if action not in options or work_id != token or (decision and action != decision):
            raise RegistryAccessDenied()
        if not existing:
            requested = _record(db, key, binding, token, action, reason)
            decision = action
    return dict(id=token, kind="review" if reason in WITHDRAWALS else "correction", reason=reason,
                decision=decision, actions=[] if requested else options, requested_at=requested)
