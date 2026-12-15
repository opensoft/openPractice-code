"""Register only the new QA site's OIDC callback. No shared realm administration."""

import json
import os
from pathlib import Path
import re
from secrets import token_hex
from time import sleep

import requests

ISSUER = "https://identity.test:8443/realms/clinicians"
CALLBACK = "/api/method/open_chart.clinician_sso.callback"


def _test_settings():
    if os.getenv("QA_EHR_DISPOSABLE") != "1" or os.getenv("QA_CLINICIAN_SSO") != "1":
        raise RuntimeError("disposable QA required")
    fixture = json.loads(Path("/workspace/qa-oidc.json").read_bytes())
    if fixture["issuer"] != ISSUER:
        raise RuntimeError("wrong test issuer")
    return fixture


def practice_settings():
    settings = _test_settings()
    for _ in range(75):
        try:
            metadata = requests.get(ISSUER + "/.well-known/openid-configuration", timeout=4,
                                    allow_redirects=False)
            if metadata.ok and metadata.json()["issuer"] == ISSUER:
                return dict(host_name="http://practice-qa.localhost:18245", open_practice_keycloak=1,
                            open_practice_keycloak_issuer=ISSUER, open_practice_keycloak_client="practice-qa",
                            open_practice_keycloak_secret=settings["practice_secret"], openchart_clinician_sso=1)
        except (requests.RequestException, KeyError, ValueError):
            pass
        sleep(2)
    raise RuntimeError("issuer unavailable")


def register(host):
    settings = _test_settings()
    if not re.fullmatch(r"oc-[a-f0-9]{24}\.localhost", host):
        raise ValueError("invalid QA host")
    client = "chart-" + host.split(".")[0]
    callback = "http://" + host + ":18245" + CALLBACK
    secret = token_hex(32)
    grant = requests.post(ISSUER + "/protocol/openid-connect/token",
                          auth=("qa-chart-registrar", settings["registrar_secret"]),
                          data={"grant_type": "client_credentials"}, timeout=10, allow_redirects=False)
    if grant.status_code != 200:
        raise RuntimeError("registrar unavailable")
    result = requests.post(
        ISSUER + "/clients-registrations/default",
        headers={"Authorization": "Bearer " + grant.json()["access_token"]},
        json=dict(clientId=client, enabled=True, publicClient=False, protocol="openid-connect",
                  clientAuthenticatorType="client-secret", secret=secret, standardFlowEnabled=True,
                  redirectUris=[callback], serviceAccountsEnabled=False, directAccessGrantsEnabled=False,
                  implicitFlowEnabled=False, attributes={"pkce.code.challenge.method": "S256"}),
        timeout=12, allow_redirects=False,
    )
    if result.status_code != 201:
        raise RuntimeError("client registration failed " + str(result.status_code))
    registered = result.json()
    if registered["clientId"] != client or registered["redirectUris"] != [callback]:
        raise RuntimeError("unconfirmed registration")
    return dict(issuer=ISSUER, client=client, secret=registered.get("secret") or secret)
