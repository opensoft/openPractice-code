"""Supply short-lived synthetic users to the isolated T026 runner, via private pipes only."""

import json
from secrets import token_urlsafe
import subprocess
import sys
from uuid import uuid4


def write(container, destination, value):
    subprocess.run(["docker", "exec", "-i", container, "/bin/bash", "-ec",
                    'umask 077; set -C; cat > "$1"', "t026", destination],
                   input=value.encode(), check=True)


def fixture_users(options):
    if options == ["--native-staff"]:
        return ("practice-admin", "portal", "facility")
    if options == ["--staff-only"]:
        return ("registrar",)
    if options == ["--household"]:
        return ("registrar", "portal", "household", "concurrent-registrar")
    if not options:
        return ("registrar", "other-registrar", "portal", "household", "facility")
    raise ValueError("Unexpected fixture mode")


def make_clients(*, split, native_staff=False):
    if native_staff and not split:
        raise ValueError("Practice signup needs its own client.")

    def registration(identifier, module):
        return dict(clientId=identifier, enabled=True, publicClient=False, secret=token_urlsafe(48),
                    standardFlowEnabled=True, implicitFlowEnabled=False, serviceAccountsEnabled=False,
                    directAccessGrantsEnabled=False, attributes={"pkce.code.challenge.method": "S256"},
                    redirectUris=["https://127.0.0.1:8443/api/method/" + module + ".callback"])

    clients = [registration("openpractice-t026", "open_practice.patient_portal.sign_in")]
    clients[0]["attributes"]["post.logout.redirect.uris"] = (
        "https://127.0.0.1:8443/api/method/open_practice.patient_portal.sign_in.entry"
    )
    if split:
        module = "open_practice.frappe_keycloak" if native_staff else "t026_host._t026_staff_oidc"
        clients.append(registration("openpractice-t026-staff", module))
    return clients


if __name__ == "__main__":
    bench, browser, realm, *options = sys.argv[1:]
    split = options[:1] == ["--split-clients"]
    registrars = options[:2] == ["--split-clients", "--native-registrars"]
    users = fixture_users(options[2:] if registrars else options[1:] if split else options)
    assert bench.startswith("openpractice-registry-t026-") and bench.endswith("-bench")
    assert browser == bench.removesuffix("-bench") + "-browser" and realm == bench + "-keycloak"
    people, accounts, subjects = [], {}, {}
    for username in users:
        local = f"synthetic.{username}@registry.test"
        password = token_urlsafe(40)
        accounts[local] = [username, password]
        subjects[local] = str(uuid4())
        people.append(dict(id=subjects[local], username=username, email=username + "@example.invalid",
                           enabled=True, emailVerified=True, firstName="Synthetic", lastName=username.title(),
                           credentials=[dict(type="password", value=password, temporary=False)]))
    clients = make_clients(split=split, native_staff=registrars or options == ["--split-clients", "--native-staff"])
    config = dict(realm="portal-test", enabled=True, registrationAllowed=False, sslRequired="all",
                  users=people, clients=clients)
    write(bench, "/tmp/t026-client", clients[0]["secret"])
    if split:
        write(bench, "/tmp/t026-staff-client", clients[1]["secret"])
    write(bench, "/tmp/t026-subjects", json.dumps(subjects))
    write(browser, "/tmp/t026-users", json.dumps(accounts))
    write(realm, "/opt/keycloak/data/import/portal-test-realm.json", json.dumps(config))
    write(realm, "/opt/keycloak/data/ready", "ready")
