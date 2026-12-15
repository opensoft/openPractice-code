"""Stable, server-owned destinations for a single disposable practice hub."""
from hashlib import sha256
import re


def reference(doc):
    if not doc.name or not doc.request_id:
        raise ValueError("missing_saved_practice")
    return sha256(f"openchart-qa-v1\0{doc.name}\0{doc.request_id}".encode()).hexdigest()


def destination(ref):
    if not re.fullmatch("[0-9a-f]{64}", ref):
        raise ValueError("invalid_reservation")
    return f"oc-{ref[:24]}.localhost", "oc_" + ref[:24]


def public_state(state):
    if state not in ("queued", "provisioning", "failed", "connected"):
        raise ValueError("invalid_state")
    return {"state": state, "connected": state == "connected"}


def resolve_route(row, cfg, pair, actor):
    if (row.state != "connected" or row.hostname != destination(row.request_ref)[0]
            or row.hostname != cfg["peer_site"] or pair != row.pair
            or row.integration_user != cfg["integration_user"]
            or set(cfg["operators"]) != {row.operator}
            or actor not in (row.operator, row.integration_user)):
        raise ValueError("unbound_workspace")
    return cfg
