"""Disposable three-site bench. Only the private test network can reach these services."""

import json
import os
import shutil
import subprocess as sp
import time
import uuid
from pathlib import Path
from secrets import token_hex

if not __debug__:
    raise RuntimeError("The synthetic lab requires assertions. Disable optimized Python mode.")

ROOT = Path(__file__).resolve().parents[2]
HERE = ROOT / "deploy/test17"
RUN = ROOT / ".venv/test17"
KC = "quay.io/keycloak/keycloak@sha256:7e66a96e4739239070aeaf72e4c5decf0f7f682cfc725b9f7ea2b336eaba38b3"
PW = "mcr.microsoft.com/playwright@sha256:02bbb2155cd7109e3e9c741941097ed1608cf8b6fa44ee2595896da2bdc1f471"
BENCH = "sha256:68ac007abbde8768c5213fd66a539ab272c51f08b90b3643be3dd011cb9e6e8e"
SITES = ["practice", "north", "south"]
H = "https://home.test:8443/realms/home"
P = "https://partner.test:8443/realms/partner"
APP = "https://practice.test:8000"
BASE = "/home/frappe/frappe-bench"
PEOPLE = ["staff", "doctor", "other"]
WEB_DIR = "/home/frappe/.test17"
BROWSER_DIR = "/root/.test17"
ISSUER_DIR = "/opt/keycloak/data/test17"
DB_INPUT = RUN / "database-secret"
DB_MOUNT = "/run/secrets/test17-db"
CERT = "cert.pem"
SITE_INPUT = "config.json"
BROWSER_INPUT = "users.json"
LABEL = "openpractice.test17="
RUN_LABEL = "label=" + LABEL
LOCAL_ENGINE = "unix:///var/run/docker.sock"


def docker(*args, capture=False, **kwargs):
    return sp.run(
        ["docker", *args], check=True, text=True, stdout=sp.PIPE if capture else None, **kwargs
    ).stdout


def name(key):
    prefix = (RUN / "prefix").read_text()
    assert prefix.startswith("opt17-") and len(prefix) == 18
    return prefix + "-" + key


def client(key, redirect):
    return dict(
        clientId=key,
        secret=cfg[key],
        redirectUris=[redirect]
        + ([APP + "/api/method/open_practice.staff_sso.callback"] if key == "broker" else []),
        protocol="openid-connect",
        fullScopeAllowed=False,
        publicClient=False,
        standardFlowEnabled=True,
        directAccessGrantsEnabled=False,
        implicitFlowEnabled=False,
        attributes={
            "pkce.code.challenge.method": "S256",
            "post.logout.redirect.uris": APP + "/connected-logins",
        },
        protocolMappers=[
            dict(
                name="source",
                protocol="openid-connect",
                protocolMapper="oidc-usersessionmodel-note-mapper",
                config={
                    "user.session.note": "identity_provider",
                    "claim.name": "source",
                    "id.token.claim": "true",
                    "jsonType.label": "String",
                },
            )
        ],
    )


def user(who, realm):
    uid = str(uuid.uuid4())
    cfg[realm + "_ids"][who] = uid
    email = who + "@" + ("home" if who == "other" else realm) + ".example.org"
    return dict(
        id=uid,
        username=who,
        email=email,
        emailVerified=True,
        enabled=True,
        firstName="Synthetic",
        lastName=who.title(),
        credentials=[dict(type="password", value=cfg[realm + "_" + who], temporary=False)],
    )


def realms():
    for realm in ("home", "partner"):
        obj = dict(
            realm=realm,
            enabled=True,
            sslRequired="all",
            registrationAllowed=False,
            resetPasswordAllowed=False,
            bruteForceProtected=True,
            users=[user(who, realm) for who in PEOPLE],
            clients=[],
        )
        if realm == "partner":
            obj["clients"] = [
                client("broker", H + "/broker/hospital/endpoint"),
                client("hospital", "https://hospital.test:8100/callback"),
            ]
        else:
            obj["clients"] = [
                client(
                    site,
                    "https://"
                    + site
                    + ".test:8000/api/method/"
                    + ("open_practice.staff_sso" if site == "practice" else "open_chart.staff_sso")
                    + ".callback",
                )
                for site in SITES
            ]
            # Only this temporary policy writer can configure the realm. It is
            # removed before Frappe starts and is never copied to site config.
            obj["adminPermissionsEnabled"] = True
            obj["clients"].append(
                dict(
                    clientId="pilot-setup",
                    secret=token_hex(32),
                    defaultClientScopes=["roles", "basic", "kc-admin-api"],
                    serviceAccountsEnabled=True,
                    standardFlowEnabled=False,
                    directAccessGrantsEnabled=False,
                )
            )
            obj["users"].append(
                dict(
                    username="service-account-pilot-setup",
                    enabled=True,
                    serviceAccountClientId="pilot-setup",
                    clientRoles={"realm-management": ["realm-admin"]},
                )
            )
            obj["users"].append(dict(username="out-of-scope", id=str(uuid.uuid4()), enabled=False))
            # Do not assign any realm-management role to the binding client.
            obj["clients"].append(
                dict(
                    clientId="binding",
                    fullScopeAllowed=False,
                    secret=cfg["binding"],
                    defaultClientScopes=["roles", "basic", "kc-admin-api"],
                    serviceAccountsEnabled=True,
                    standardFlowEnabled=False,
                    directAccessGrantsEnabled=False,
                )
            )
            obj["users"].append(
                dict(
                    username="service-account-binding",
                    id=str(uuid.uuid4()),
                    enabled=True,
                    serviceAccountClientId="binding",
                )
            )
            obj["authenticationFlows"] = [
                dict(
                    alias="no-registration",
                    providerId="basic-flow",
                    topLevel=True,
                    builtIn=False,
                    authenticationExecutions=[
                        dict(
                            authenticator="deny-access-authenticator",
                            requirement="REQUIRED",
                            priority=10,
                            authenticatorFlow=False,
                            userSetupAllowed=False,
                        )
                    ],
                )
            ]
            ep = P + "/protocol/openid-connect/"
            obj["identityProviders"] = [
                dict(
                    alias="hospital",
                    displayName="Hospital",
                    providerId="oidc",
                    enabled=True,
                    trustEmail=False,
                    storeToken=False,
                    hideOnLogin=True,
                    firstBrokerLoginFlowAlias="no-registration",
                    config=dict(
                        issuer=P,
                        clientId="broker",
                        clientSecret=cfg["broker"],
                        tokenUrl=ep + "token",
                        authorizationUrl=ep + "auth",
                        userInfoUrl=ep + "userinfo",
                        jwksUrl=ep + "certs",
                        validateSignature="true",
                        useJwksUrl="true",
                        pkceEnabled="true",
                        pkceMethod="S256",
                        syncMode="IMPORT",
                        defaultScope="openid email profile",
                        hideOnLoginPage="true",
                    ),
                )
            ]
        (RUN / (realm + "-realm.json")).write_text(json.dumps(obj))
    # Never send the browser's sign-in credentials to the bench.
    bench = {
        k: cfg[k]
        for k in [*SITES, "broker", "binding", "db", "admin", "home_ids", "partner_ids", "hospital"]
    }
    (RUN / SITE_INPUT).write_text(json.dumps(bench))


def container(k, image, *args, flags=(), aliases=()):
    net = name("net")
    docker(
        "run",
        "--pull=never",
        "-d",
        "--name",
        name(k),
        "--network",
        net,
        "--label",
        LABEL + net,
        "--log-driver",
        "none",
        *(v for a in aliases for v in ("--network-alias", a)),
        *flags,
        image,
        *args,
        capture=True,
    )


def cp(k, source, dest):
    docker("cp", str(source), name(k) + ":" + dest)


def exe(k, *args, **kw):
    return docker("exec", name(k), *args, **kw)


def create():
    RUN.mkdir(parents=True, mode=0o700)
    (RUN / "prefix").write_text("opt17-" + token_hex(6))
    cfg.update(
        {
            k: token_hex(24)
            for k in SITES
            + ["broker", "binding", "hospital", "db", "admin"]
            + [r + "_" + u for r in ("home", "partner") for u in PEOPLE]
        }
    )
    cfg.update(home_ids={}, partner_ids={})
    realms()
    sp.run(
        [
            "openssl",
            "req",
            "-x509",
            "-newkey",
            "rsa:2048",
            "-nodes",
            "-days",
            "1",
            "-subj",
            "/CN=Test17",
            "-addext",
            "subjectAltName="
            + ",".join("DNS:" + k + ".test" for k in SITES + ["home", "hospital", "partner"]),
            "-keyout",
            str(RUN / "key.pem"),
            "-out",
            str(RUN / CERT),
        ],
        check=True,
        stderr=sp.DEVNULL,
    )
    for f in RUN.glob("*"):
        f.chmod(0o644)  # Private parent, copies readable by non-root containers.
    docker(
        "network",
        "create",
        "--internal",
        "--label",
        LABEL + name("net"),
        name("net"),
        capture=True,
    )
    # MariaDB reads this single generated file from a read-only mount.
    # Its parent directory on the host is owner-only.
    DB_INPUT.write_text(cfg["db"])
    DB_INPUT.chmod(0o444)
    container(
        "db",
        "sha256:a106fece95d9c406df814614fb6c7922df0687a04b38810c794223e12758eca0",
        "--character-set-server=utf8mb4",
        "--collation-server=utf8mb4_unicode_ci",
        flags=[
            "--mount",
            f"type=bind,source={DB_INPUT},target={DB_MOUNT},readonly",
            "--env",
            "MARIADB_ROOT_PASSWORD_FILE=" + DB_MOUNT,
        ],
        aliases=["db"],
    )
    container(
        "redis",
        "sha256:e490f9a6ba3361161b216cfd6f2fc4126c6e41d63b4c3611fb36dd3f14757030",
        aliases=["redis"],
    )
    services()


def services():
    for r in ("partner", "home"):
        container(
            r,
            KC,
            "-c",
            f"""set -eu
while [ ! -f {ISSUER_DIR}/ready ]; do sleep 1; done
exec /opt/keycloak/bin/kc.sh start-dev --import-realm --http-enabled=false \
 --hostname=https://"""
            + r
            + f""".test:8443 --https-certificate-file={ISSUER_DIR}/cert.pem \
 --https-certificate-key-file={ISSUER_DIR}/key.pem --truststore-paths={ISSUER_DIR}/cert.pem > {ISSUER_DIR}/start.log 2>&1""",
            flags=["--entrypoint", "/bin/bash", "--env", "JAVA_OPTS_KC_HEAP=-Xms128m -Xmx640m"],
            aliases=[r + ".test"],
        )
        exe(r, "/bin/bash", "-ec", 'umask 077; mkdir "$1"', "setup", ISSUER_DIR)
        for f in (CERT, "key.pem"):
            cp(r, RUN / f, ISSUER_DIR + "/")
        exe(r, "mkdir", "-p", "/opt/keycloak/data/import")
        cp(r, RUN / (r + "-realm.json"), "/opt/keycloak/data/import/" + r + "-realm.json")
        exe(r, "touch", ISSUER_DIR + "/ready")
    container(
        "web",
        BENCH,
        "sleep",
        "infinity",
        aliases=[k + ".test" for k in SITES + ["hospital"]],
        flags=[
            "-e",
            "REQUESTS_CA_BUNDLE=/home/frappe/.test17/cert.pem",
            "-e",
            "SSL_CERT_FILE=/home/frappe/.test17/cert.pem",
        ],
    )
    exe("web", "mkdir", "-m", "700", WEB_DIR)
    for f in (CERT, "key.pem", SITE_INPUT):
        cp("web", RUN / f, WEB_DIR + "/")
    docker(
        "exec",
        "-u",
        "0",
        name("web"),
        "bash",
        "-ec",
        "chown frappe /home/frappe/.test17/config.json && chmod 600 /home/frappe/.test17/config.json",
    )
    container("browser", PW, "sleep", "infinity", flags=["--shm-size", "1g"])
    exe("browser", "mkdir", "-m", "700", BROWSER_DIR)
    exe("browser", "mkdir", BROWSER_DIR + "/node_modules")
    cp("browser", ROOT / ".venv/node_modules/playwright-core", BROWSER_DIR + "/node_modules/")
    cp("browser", RUN / CERT, BROWSER_DIR + "/")
    # Only browser fixtures, never service credentials.
    (RUN / BROWSER_INPUT).write_text(
        json.dumps(
            {k: cfg[k] for k in cfg if k.startswith(("home_", "partner_")) and not k.endswith("_ids")}
        )
    )
    cp("browser", RUN / BROWSER_INPUT, BROWSER_DIR + "/")
    for issuer in (H, P):
        wait_for_issuer(issuer)
    verify_network()
    configure_permissions()
    # Keycloak has imported the home definitions into its ephemeral database.
    # Keep neither a reusable provisioning file nor a writer in the running lab.
    exe("home", "/bin/bash", "-ec", "rm -f -- /opt/keycloak/data/import/home-realm.json")
    (RUN / "home-realm.json").unlink()
    (RUN / SITE_INPUT).unlink()
    (RUN / BROWSER_INPUT).unlink()
    DB_INPUT.unlink()


def wait_for_issuer(issuer):
    assert issuer in (H, P)
    exe(
        "web",
        "env/bin/python",
        "-c",
        f"""
import requests,time
for _ in range(90):
    try:
        r=requests.get("{issuer}/.well-known/openid-configuration",timeout=3,allow_redirects=False)
        if r.ok and r.json()["issuer"]=="{issuer}": break
    except requests.RequestException: pass
    time.sleep(2)
else: raise TimeoutError("Test issuer did not become ready")
""",
    )


def verify_network():
    net = name("net")
    assert (
        docker(
            "network", "inspect", net, "--format", "{{.Internal}} {{len .Containers}}", capture=True
        ).strip()
        == "true 6"
    )
    services = [name(k) for k in ["web", "db", "redis", "partner", "home", "browser"]]
    checks = docker(
        "inspect",
        *services,
        "--format",
        '{{.State.Running}} {{len .HostConfig.PortBindings}} {{len .NetworkSettings.Networks}} {{index .Config.Labels "openpractice.test17"}}',
        capture=True,
    )
    assert checks.splitlines() == ["true 0 1 " + net] * len(services)
    print("Verified isolated test network, six services, zero host ports", flush=True)


def cleanup():
    net = name("net")
    ids = docker("ps", "-aq", "--filter", RUN_LABEL + net, capture=True).split()
    if ids:
        volumes = docker(
            "inspect",
            *ids,
            "--format",
            '{{range .Mounts}}{{if eq .Type "volume"}}{{.Name}} {{end}}{{end}}',
            capture=True,
        ).split()
        docker("rm", "-fv", *ids, capture=True)
        if volumes:
            remaining = set(docker("volume", "ls", "-q", capture=True).split())
            assert not remaining.intersection(volumes), "Disposable volume retained"
    if (
        net
        in docker(
            "network",
            "ls",
            "--filter",
            RUN_LABEL + net,
            "--format",
            "{{.Name}}",
            capture=True,
        ).split()
    ):
        docker("network", "rm", net, capture=True)
    assert not docker("ps", "-aq", "--filter", RUN_LABEL + net, capture=True).strip()
    assert net not in docker("network", "ls", "--format", "{{.Name}}", capture=True).split()
    assert not RUN.is_symlink() and RUN.resolve() == RUN and RUN.parent.parent == ROOT
    shutil.rmtree(RUN)
    print("Removed disposable realms, sites, network, volumes and temporary files")


cfg = {}


def sync(boot=False):
    import tarfile
    import tempfile

    chart = Path(os.environ["CHART_ROOT"])
    paths = [
        (ROOT / "src/open_practice", "apps/open_practice/src/open_practice"),
        (chart / "open_chart", "apps/open_chart/open_chart"),
        (HERE, "test17"),
    ]
    with tempfile.TemporaryFile() as data:
        with tarfile.open(mode="w", fileobj=data) as tar:
            for folder, location in paths:
                for f in sorted(folder.rglob("*")):
                    if f.is_file() and "__pycache__" not in f.parts and not f.is_symlink():
                        tar.add(f, arcname=location + "/" + str(f.relative_to(folder)))
        data.seek(0)
        if boot:
            docker(
                "exec",
                "-u",
                "0",
                name("web"),
                "bash",
                "-ec",
                "for a in apps/open_practice/src/open_practice apps/open_chart/open_chart; do "
                'if [ ! -e /home/frappe/.test17/base-${a##*/} ]; then mv "$a" /home/frappe/.test17/base-${a##*/}; mkdir "$a"; chown frappe "$a"; fi; done',
            )
        cmd = "set -eu; tar -xf - --no-same-owner; "

        if boot:
            cmd += (
                "cd sites; "
                + BASE
                + "/env/bin/python -u ../test17/prepare.py > /home/frappe/.test17/setup.log 2>&1"
            )
        sp.run(["docker", "exec", "-i", name("web"), "bash", "-c", cmd], stdin=data, check=True)


def verify_permissions():
    exe("web", "bash", "-c", "cd sites && " + BASE + "/env/bin/python ../test17/control.py permissions")


def serve():
    sync()
    for port, app, workers in [(8000, "serve", 4), (8100, "hospital", 1)]:
        cmd = f"""set -eu
cd sites
test ! -f /home/frappe/.test17/{app}.pid || {{ kill -TERM "$(cat /home/frappe/.test17/{app}.pid)" && sleep 2; }}
exec ../env/bin/gunicorn --workers {workers} --timeout 90 --pid /home/frappe/.test17/{app}.pid \
  --pythonpath ../test17 --bind 0.0.0.0:{port} --keyfile=/home/frappe/.test17/key.pem --certfile=/home/frappe/.test17/cert.pem \
  --error-logfile /home/frappe/.test17/{app}.log {app}:application"""
        docker("exec", "-d", name("web"), "bash", "-c", cmd)


def fixture(action):
    if action == "outage":
        docker("stop", "--timeout", "10", name("partner"), capture=True)
    elif action == "recover":
        docker("start", name("partner"), capture=True)
        wait_for_issuer(P)
    elif action == "audit":
        exe(
            "web",
            "env/bin/python",
            "-c",
            """
from pathlib import Path
hospital=Path("/home/frappe/.test17/hospital-decisions.log").read_text().splitlines()
assert "hospital signed in" in hospital and set(hospital)<={"hospital signed in","hospital denied"}
print("hospital safe audit decisions",len(hospital))
for k in ("practice","north","south"):
    lines=(Path("sites")/(k+".test")/"logs/staff_sign_in.log").read_text().splitlines()
    events=[line.split("staff_sign_in ")[-1] for line in lines]
    required=({"connected","cancelled","disconnected","practice signed in","practice denied",
               "local logout","coordinated logout","practice access ended"} if k=="practice"
              else {"chart opened","chart access ended"})
    assert required.issubset(events), sorted(required-set(events))
    assert all(s in required|{"chart authorization denied","chart denied"} for s in events)
    print(k, "safe audit decisions",len(events))""",
        )
    else:
        assert action in (
            "clear",
            "baseline",
            "disable",
            "expire-attempt",
            "expire-session",
            "restore",
            "revoke",
            "permissions-revoked",
            "fallback",
            "no-fallback",
            "linked",
            "unlinked",
            "compare",
        )
        exe(
            "web", "bash", "-c", "cd sites && " + BASE + "/env/bin/python ../test17/control.py " + action
        )
        if action.startswith("expire-"):
            time.sleep(2)
        if action in ("fallback", "no-fallback", "disable"):
            # Frappe caches each worker's site configuration for up to a minute.
            exe("web", "bash", "-ec", 'kill -HUP "$(cat /home/frappe/.test17/serve.pid)"')
            time.sleep(3)


def exercise():
    cp("browser", HERE / "browser.cjs", BROWSER_DIR + "/")
    with sp.Popen(
        [
            "docker",
            "exec",
            "-i",
            "-e",
            f"NODE_EXTRA_CA_CERTS={BROWSER_DIR}/{CERT}",
            name("browser"),
            "node",
            BROWSER_DIR + "/browser.cjs",
        ],
        text=True,
        stdin=sp.PIPE,
        stdout=sp.PIPE,
    ) as test:
        passed = []
        try:
            for line in test.stdout:
                print(line.strip(), flush=True)
                if line.startswith("FIXTURE "):
                    fixture(line.split()[1])
                    print("done", file=test.stdin, flush=True)
                if line.startswith("PASS ID-"):
                    passed.append(line.strip())
        finally:
            test.stdin.close()
        assert test.wait() == 0
        assert passed == ["PASS ID-%02d" % n for n in range(1, 11)]


def run():
    if RUN.exists() or RUN.is_symlink():
        raise RuntimeError("Test 17 already has a local run directory")
    if os.environ.get("DOCKER_HOST", LOCAL_ENGINE) != LOCAL_ENGINE:
        raise RuntimeError("Use the local Docker engine only")
    endpoint = docker(
        "context", "inspect", "--format", "{{.Endpoints.docker.Host}}", capture=True
    ).strip()
    if endpoint != LOCAL_ENGINE:
        raise RuntimeError("Use the local Docker socket only")
    if not (Path(os.environ["CHART_ROOT"]) / "open_chart/staff_sso.py").is_file():
        raise ValueError("CHART_ROOT must point to the openChart pilot worktree")
    if not (ROOT / ".venv/node_modules/playwright-core").is_dir():
        raise ValueError("Install the browser driver locally first")
    try:
        create()
        sync(boot=True)
        verify_permissions()
        print("Site checks passed and setup access removed", flush=True)
        fixture("baseline")
        fixture("unlinked")
        serve()
        exercise()
    finally:
        if (RUN / "prefix").exists():
            cleanup()


def configure_permissions():
    realm = json.loads((RUN / "home-realm.json").read_text())
    ids = {u["username"]: u["id"] for u in realm["users"] if "id" in u}
    clients = {c["clientId"]: c for c in realm["clients"]}
    data = {
        "ca": (RUN / CERT).read_text(),
        "actor": ids["service-account-binding"],
        "members": [ids[who] for who in PEOPLE],
        "excluded": ids["out-of-scope"],
        "temporary": clients["pilot-setup"]["secret"],
        "binding": clients["binding"]["secret"],
    }
    # No site, application process, browser or command line gets the setup secret.
    docker(
        "run",
        "--rm",
        "--pull=never",
        "--network",
        name("net"),
        "--log-driver",
        "none",
        "--label",
        LABEL + name("net"),
        "-i",
        "--entrypoint",
        BASE + "/env/bin/python",
        BENCH,
        "-u",
        "-c",
        (HERE / "permissions.py").read_text(),
        input=json.dumps(data),
    )


if __name__ == "__main__":
    run()
