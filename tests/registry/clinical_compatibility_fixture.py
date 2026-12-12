"""EB-10 check for one synthetic link. No sender, admission change or cutover record."""

from decimal import Decimal, InvalidOperation
import json

from open_practice.ehr_contract import EhrRefusal
from open_practice.registry.clinical_changes import CORRECT, WITHDRAW, _change, _historical


def _identity(ref, candidate):
    kind, identifier, version = ref
    pointer = {"resource_type": kind, "id": identifier, "version": version}
    # Do not let numeric equivalence or set deduplication repair a lossy version.
    schema = candidate.evolve(schema=candidate.schema["$defs"]["resourceRef"])
    if type(version) is not int or not schema.is_valid(pointer):
        raise EhrRefusal()
    # Python and ECMAScript disagree on some whitespace, including a BOM.
    # Require a nonblank character for both without changing the reference.
    if not any(not char.isspace() and char != "\ufeff" for char in identifier):
        raise EhrRefusal()
    try:
        identifier.encode("utf-8")
    except UnicodeError:
        raise EhrRefusal() from None
    return ref


def _reference(item, candidate):
    return _identity((item["resource_type"], item["id"], item["version"]), candidate)


def _predecessor(older, current):
    if not any(ref[:2] == older[:2] and ref[2] > older[2] for ref in current):
        raise EhrRefusal()


def message_references(message, link, legacy, candidate):
    """Keep original 1.0 semantics. Check identities, never relabel the message."""
    if not isinstance(message, dict) or not legacy.is_valid(message) or not link.matches(message):
        raise EhrRefusal()
    body = message["payload"]
    kind = message["message_type"]
    if kind == "facts.result":
        if body == {"result": "no_billable_facts"}:
            return set()
        if body["result"] != "facts" or "encounter" not in body:
            raise EhrRefusal()
        visit = body["encounter"]
        refs = {_identity(("Encounter", visit["id"], visit["version"]), candidate)}
        for key, resource in (("conditions", "Condition"), ("procedures", "Procedure")):
            for item in body.get(key, ()):
                if item["encounter_ref"] != visit["id"]:
                    raise EhrRefusal()
                ref = _identity((resource, item["id"], item["version"]), candidate)
                refs.add(ref)
                if "supersedes" in item:
                    previous = _reference(item["supersedes"], candidate)
                    _predecessor(previous, [ref])
                    refs.add(previous)
        return refs

    if kind not in ("encounter.documentation_final", WITHDRAW, CORRECT):
        raise EhrRefusal()
    refs = {_reference(item, candidate) for item in body["resource_refs"]}
    previous = {_reference(item, candidate) for item in body.get("supersedes", ())}
    if kind == CORRECT:
        if not previous:
            raise EhrRefusal()
        for older in previous:
            _predecessor(older, refs)
    if kind == WITHDRAW and body.get("retraction_reason") == "entered_in_error" and previous:
        # EB-15 requires separate reconciliation of extra pointers on a coded retraction.
        raise EhrRefusal()
    return refs | previous


def _unique_fields(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise EhrRefusal()
        result[key] = value
    return result


def _reject_constant(_value):
    raise EhrRefusal()


def _decode(wire):
    if not isinstance(wire, bytes):
        raise EhrRefusal()
    try:
        return json.loads(wire.decode("utf-8"), parse_float=Decimal, parse_constant=_reject_constant,
                          object_pairs_hook=_unique_fields)
    except (InvalidOperation, ValueError, RecursionError):
        pass
    raise EhrRefusal()


def check_history(changes, link_id, legacy, candidate, pending):
    """Snapshot one synthetic link and an immutable tuple of queued 1.0 fixtures.

    The linked mock completes its reads under this same immediate transaction.
    The check has no effect on the journal, the original deliveries or admission.
    """
    with changes.store.transaction():
        link = _historical(changes.row(link_id))
        scope = changes._scope(link)
        db = changes.store.db
        rows = db.execute("SELECT kind,ref,version FROM facts WHERE scope=?", (scope,))
        refs = {_identity(tuple(row), candidate) for row in rows}
        # Never let a missing history row erase a billed version from the review.
        # Validate before deduplication. SQLite treats 1 and 1.0 as equal.
        used = db.execute("SELECT kind,ref,version FROM provenance WHERE scope=?", (scope,))
        if any(_identity(tuple(row), candidate) not in refs for row in used):
            raise EhrRefusal()

        seen = {}
        for wire in pending:
            message = _decode(wire)
            refs.update(message_references(message, link, legacy, candidate))
            # Match the receiver's EB-15 comparison on the decoded copy only.
            message["message_id"] = message["message_id"].lower()
            if message["message_type"] == WITHDRAW:
                _change(message)
            key = changes.route.practice_id, message["issuer"], message["message_id"]
            # A read may include exact fractional quantities. Compare decoded
            # values in memory without reserializing them or rounding to floats.
            if seen.setdefault(key, message) != message:
                raise EhrRefusal()
            prior = changes.store.acceptance(key)
            if prior:
                # Only changes have acceptance receipts in the 1.0 journal.
                if message["message_type"] not in (WITHDRAW, CORRECT):
                    raise EhrRefusal()
                if changes.links.tokens.fingerprint("clinical_delivery", message) != prior["digest"]:
                    raise EhrRefusal()
        return frozenset(refs)
