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

The runner creates new synthetic identities, site users and grants on every run.
It checks the network and effective client permissions before starting the web
workers. Chromium exercises ten cases, including a lost confirmation response
and disconnect with a launch in progress. The runner compares account, grant
and appointment history with the baseline and checks the decision logs.
Test controls run outside the web application. They remove North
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
  and reads the result back. First-broker registration is disabled. A retry
  must confirm the same pair. Only a completed disconnect produces the brief
  server-side receipt used to display success.
- Each chart checks a fresh home assertion against its explicit local
  clinician binding and the selected practice. The one-use launch lasts 45
  seconds. Each chart authenticates to the practice over HTTPS with a distinct
  server credential. The practice verifies the caller before consuming a
  launch. The chart checks the current practice grant and session again
  before protected requests. A missing request hook prevents pilot sign-in.
- Disconnect requires fresh home proof, a local password and an available
  recovery route. Local logout retires the practice session and dependent
  launches. Coordinated logout ends the home sessions. Hospital logout stays
  independent.

## Operational limits

During setup, a one-shot process uses the temporary `pilot-setup` client's
`realm-admin` role in the disposable home realm to install
[Keycloak fine-grained permissions](https://www.keycloak.org/docs/latest/server_admin/#_fine_grained_permissions).
It verifies the allowed users and an excluded control, then deletes the setup
client before site installation. The setup credential stays out of application
and browser configuration. Browser passwords stay out of the bench.

The runtime `binding` service has no realm-management roles. Its `view` and
`manage` permissions cover exactly the three seeded home user IDs. The app
checks ownership against the same fixed roster and stops if it cannot read any
member. These checks assume the roster is exhaustive. The service uses the
[Admin REST API](https://www.keycloak.org/docs-api/latest/rest-api/index.html)
for link changes, recovery checks and logout. User management still allows
actions beyond changing login links. Keep this setup isolated. Any wider use
requires a separately reviewed capability boundary, assurance and recovery
policy, cross-site trust and a way to establish complete ownership.

The clinician landing pages display only synthetic account and practice names.
They grant no clinical, signing or billing permissions. This test covers login
linking separately from Test 14 patient matching, clinical exchange and portal
access. It does not authorize a release or an environment change.
