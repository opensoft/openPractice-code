"""One-time provisioning and functional authorization checks for the synthetic home realm."""

import json
import sys
from tempfile import NamedTemporaryFile
from uuid import UUID

import requests

ROOT = "https://home.test:8443"
ADMIN = ROOT + "/admin/realms/home"
TOKEN = ROOT + "/realms/home/protocol/openid-connect/token"


def expect(response, *statuses):
    if response.status_code not in statuses:
        raise RuntimeError(f"Unexpected Keycloak status {response.status_code}, expected {statuses}")
    return response


def session(client, secret, ca):
    response = requests.post(
        TOKEN,
        auth=(client, secret),
        verify=ca,
        data={"grant_type": "client_credentials"},
        allow_redirects=False,
        timeout=10,
    )
    auth = requests.Session()
    auth.verify = ca
    auth.headers.update({"Authorization": "Bearer " + expect(response, 200).json()["access_token"]})
    return auth


def identifier(value):
    # The pilot provisions only canonical UUIDs. Never build admin paths from raw input.
    if not isinstance(value, str) or str(UUID(value)) != value:
        raise ValueError("Expected a canonical realm identifier")
    return str(UUID(value))


def install(config, ca):
    writer = session("pilot-setup", config["temporary"], ca)

    def client_id(name):
        data = expect(writer.get(ADMIN + "/clients", params={"clientId": name}, timeout=10), 200).json()
        if len(data) != 1 or data[0]["clientId"] != name:
            raise RuntimeError("Expected one " + name + " client")
        return identifier(data[0]["id"])

    setup_id = client_id("pilot-setup")
    base = ADMIN + "/clients/" + client_id("admin-permissions") + "/authz/resource-server"
    resources = [identifier(member) for member in config["members"]]
    excluded = identifier(config["excluded"])
    actor = identifier(config["actor"])
    if len(resources) != 3 or len(set(resources) | {actor, excluded}) != 5:
        raise ValueError("Expected exactly three existing staff identities")
    policy = "pilot-binding-only"
    permission = "pilot-members-only"
    print("Configuring a user policy for the binding service")
    expect(
        writer.post(
            base + "/policy/user",
            json={"name": policy, "logic": "POSITIVE", "users": [actor]},
            timeout=10,
        ),
        201,
    )
    print("Scoping view and manage to three user IDs")
    expect(
        writer.post(
            base + "/permission/scope",
            json={
                "name": permission,
                "resourceType": "Users",
                "scopes": ["view", "manage"],
                "resources": resources,
                "policies": [policy],
            },
            timeout=10,
        ),
        201,
    )
    print("Checking effective permissions")
    binding = session("binding", config["binding"], ca)
    for subject in resources:
        record = expect(binding.get(ADMIN + "/users/" + subject, timeout=10), 200).json()
        access = record["access"]
        if not (access.get("manage") and access.get("view")) or any(
            access.get(k) for k in ("mapRoles", "impersonate", "manageGroupMembership")
        ):
            raise RuntimeError("Unexpected binding service permissions")
    expect(binding.get(ADMIN + "/users/" + excluded, timeout=10), 403, 404)
    print("Verified three authorized accounts and one excluded control")
    expect(writer.delete(ADMIN + "/clients/" + setup_id, timeout=10), 204)
    writer.close()
    binding.close()
    print("Removed temporary policy writer")


if __name__ == "__main__":
    settings = json.load(sys.stdin)
    with NamedTemporaryFile("w", suffix=".pem") as certificate:
        certificate.write(settings.pop("ca"))
        certificate.flush()
        install(settings, certificate.name)
