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


def _saved(existing, key, binding):
    token, proof, requested = existing[3:]
    try:
        stamp = datetime.fromisoformat(requested)
        valid = (stamp.tzinfo == timezone.utc and stamp.isoformat() == requested
                 and len(token) == 64 and bytes.fromhex(token).hex() == token)
    except (ValueError, TypeError):
        valid = False
    if tuple(existing[:3]) != binding or not valid or proof != fingerprint([key, binding, token, requested]):
        raise RegistryAccessDenied()
    return token, requested


def correction_work(db, peer, case, receipt, user, actor, *, work_id=None, action=None):
    """One staff request per submitted case. The caller locks the verified upload and peer."""
    key = fingerprint(receipt.batch), fingerprint(case.name)
    owner = fingerprint([actor.practice_id, actor.office_id, actor.roster_id, actor.party_id])
    binding = (fingerprint(user), owner, receipt.evidence)
    existing = db.execute(
        """SELECT login,actor,upload_digest,work,proof,requested FROM correction_requests
           WHERE submission=? AND charge=?""", key,
    ).fetchone()
    if existing:
        token, requested = _saved(existing, key, binding)
    else:
        sources = _sources(db, peer, case.chart_revision)
        if not sources:
            if work_id is not None or action is not None:
                raise RegistryAccessDenied()
            return None
        token = fingerprint([key, binding, peer.scope, case.chart_revision, sources])
        requested = None
    if work_id is not None or action is not None:
        if action != "correct" or work_id != token:
            raise RegistryAccessDenied()
        if not existing:
            requested = datetime.now(timezone.utc).isoformat()
            proof = fingerprint([key, binding, token, requested])
            db.execute("INSERT INTO correction_requests VALUES(?,?,?,?,?,?,?,?)",
                       (*key, *binding, token, proof, requested))
    return dict(id=token, kind="correction", reason="corrected",
                decision="correct" if requested else None, actions=[] if requested else ["correct"],
                requested_at=requested)
