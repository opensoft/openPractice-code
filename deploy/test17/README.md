# Test 17 · Staff and clinician sign-in

This is an opt-in v0.2.1 pilot for six fixed HTTPS hosts on a private Docker
network. It runs openPractice and two openChart sites in a single Frappe 16
bench. The synthetic hospital has a separate sign-in. Keycloak runs a home
realm and a partner realm on separate containers. The clinic and the two
chart sites each have their own home client. No host ports are published.

## Run locally

Use an existing openChart code checkout containing the companion staff SSO
receiver. The runner needs the local Docker socket, Python 3, OpenSSL, Node.js,
and the cached images pinned in `lab.py`. The Frappe base is the local
synthetic image with Frappe 16.65.0. The runner replaces its application
sources inside the temporary container. It never pulls or publishes images.

From this code checkout on Linux, install the browser driver in the ignored
tools directory and point `CHART_ROOT` at the reviewed companion checkout.

```sh
npm install --prefix .venv --no-save --no-audit --ignore-scripts playwright-core@1.61.1
export CHART_ROOT=/home/brett/projects/workTrees/openChart-code/test17-staff-sso
python3 -B -u deploy/test17/lab.py
```

The runner builds new synthetic identities, site users and grants on every run.
It checks the network and client configuration, records a baseline, drives
Chromium and compares the final account and appointment history with the
baseline. Test controls run outside the web application. They remove North
membership, change the recovery setting, expire temporary state and stop and
restart the test partner issuer. The final checks disable the pilot and
verify the original sign-in path.

The runner removes its labelled containers, anonymous volumes, network and
private run directory on exit. If the host interrupts the runner, inspect
the prefix in `.venv/test17/prefix` and the matching Docker labels. From
`deploy/test17`, run `python3 -B -c 'import lab; lab.cleanup()'` for that
interrupted run only. Never attach a different network or mount live data.

## Identity and access

- The local user already has a verified home issuer and subject. Both routes
  preserve that identity. The app never uses email to create or merge an account.
- A user opens **My Account → Connected Logins**, proves both sign-ins and
  confirms the displayed accounts. Both proof and broker use the same registered
  partner client so their subject identifiers have the same scope. The hospital
  application has its own independent client.
- The home realm owns the federated identity. The adapter serializes changes
  by home account and partner identity, checks ownership in both directions
  and reads the result back. Disable automatic first-broker registration.
- Each chart checks a fresh home assertion against its explicit local
  clinician binding and the selected practice. The one-use launch lasts 45
  seconds. The chart checks the current practice grant and session again
  before protected requests. A missing request hook prevents pilot sign-in.
- Disconnect requires fresh home proof, a local password and an available
  recovery route. Local logout retires the practice session and dependent
  launches. Coordinated logout ends the home sessions. Hospital logout stays
  independent.

## Operational limits

The disposable home service client can manage users in that realm. It uses
the [Keycloak Admin REST API](https://www.keycloak.org/docs-api/latest/rest-api/index.html)
and the [admin API audience](https://www.keycloak.org/docs/latest/upgrading/).
This permission is too broad for a shared realm. Keep the client, its broker
credentials and these test settings confined to the generated environment.
Review a narrower identity-management service, assurance policy and cross-site
trust before considering use outside this pilot.

The clinician landing pages display only synthetic account and practice names.
They grant no clinical, signing or billing permissions. This test covers login
linking separately from Test 14 patient matching, clinical exchange and portal
access. It does not authorize a release or an environment change.
