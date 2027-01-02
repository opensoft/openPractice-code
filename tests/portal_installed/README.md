# Installed v0.3.0 portal walkthrough

This is an opt-in, synthetic development site for the three portal workflows. Use a fresh disposable registry instance with no external integrations. Keep it isolated from real patient, billing, identity, calendar and QA services. The accounts, evidence, rosters, clinicians and availability are fixtures. The registry, Session Desk, permissions, Frappe cookies, database and audit anchor are real components of this local installation.

## Try the installed site

Use the loopback HTTPS portal at `/flutter/`. Choose **Login** and open the local operator's private credentials file. Use a different browser profile for staff. Navigation refreshes the current account, and confirming a choice checks the original scope. After an expired page, reload and check the saved results.

1. Sign in as **Maya**, select **Add Login**, and submit the four prefilled household registrations. No invitations are needed. No scheduling access is granted by submission.
2. Sign in as **Staff** and select **Review registrations**. Approve each person separately after checking the synthetic information. A possible registry match stays pending for identity review.
3. Select **My Accounts** in Maya's browser. Select **Schedule family**, choose family members and select **Find appointments**. Review the same-day consecutive times before confirming. Reload to see the saved Session Desk records. **Lea** has a separate household.
4. Sign in as **Shift**, open **Willow Court**, select the three residents and save for the next shift. Maya or Staff can open the same roster and select **Add to rounds**. No date or provider is required. An existing undated request and a weekly series cannot be combined for one admission.
5. Staff can select two residents at **Pine Lodge** and request three weekly rounds. **Plan rounds** shows demand and available shifts. Confirm one Friday's coverage to see two requests fit and four stay pending. This confirms availability only. Booking visits requires another review and confirmation. The 180-minute Monday includes 30 minutes of travel and five of setup, leaving 145 minutes for patients.

### Review changes before saving

- Under **Confirmed appointments**, select **Choose visits to cancel**. Choose one or more appointments and review the exact patients and times. **Keep appointments** exits without canceling. The separate `cancel` permission is explicit in both synthetic households. Existing sites retain their original grants until a new permission is explicitly authorized.
- From Willow Court's **Awaiting review** list, select **Review dates for Resident A1**. Choose a date for an undated request. After confirmation, return to the same resident to move that request or add another date. A date is a request for practice review and does not reserve a visit.
- Under **Plan rounds**, choose **Review Friday coverage · Pine Lodge**. The proposal shows the fewest additional Fridays that accommodate the most outstanding requests without displacing a visit that already fits. Check the dates, time zone, travel, setup and remaining demand. Coverage is confirmed together after rechecking the current calendar. Individual dates are also available.

### Move, book and acknowledge

- As **Maya**, select **Choose visits to move**. Pick Alex and Jo and select **Review new times**. The earliest consecutive block on each of the two later Mondays is offered with the same provider. Under **Other available times**, choose the date and review the exact slots before confirming. New family bookings also offer alternate dates if the first day fills up. Confirming replaces only the selected appointments and retains their history. **Keep appointments** leaves the schedule unchanged.
- As **Staff**, open **Plan rounds** and select **Review visits · Willow Court**. Check the provider, local times, residents and pending count. **Confirm visits** saves an individual Session Desk appointment for each fitting request. The full shift, including travel, setup and any unused time, then blocks other bookings for that provider. Outstanding requests stay in the queue. The original three facilities each have one assigned clinician. Cedar Grove has two.
- As **Shift**, reopen **Willow Court**. Under **Upcoming visits**, select the visits to acknowledge and review the names and times. Confirming records receipt for the facility. **Maya** can see the acknowledgment on that roster. It does not change any appointment.

### Book a published shift or use a team

- As **Shift**, open **Willow Court**. Under **Published rounds**, review the published Monday. Check the patients, times and any remaining requests. Confirming books the visible requests that fit and reserves the entire shift. Choose **Back to roster** to leave it unchanged. This permission is specific to Shift at Willow Court. Maya can continue to submit requests. A confirmation from either the facility or practice invalidates a competing review.
- As **Staff**, open **Plan rounds** and select **Review visits · Cedar Grove**. Five residents need Tuesday visits. Each of two synthetic clinicians has 65 minutes, including 30 minutes of travel and five for setup. Two 15-minute visits fit per clinician, at 13:20 and 13:35. Check the two assignments at each time and the one pending request before booking. Keep the requests to leave the schedule unchanged.
- The team uses first-fit scheduling on confirmed fixed windows. Each clinician's calendar and registry eligibility are checked independently. Direct facility booking is limited to explicitly published single-clinician shifts. Staff handle parallel visits. The fixture supplies travel estimates and eligible assignments. It does not compute routes or verify external credentials.

Run the saved-state checks below before confirming any of these changes. The roster starts showing upcoming visits after staff books them.

## Prepare a local fixture

Use the isolated Frappe 16 environment and service pins described in [the registry deployment guide](../../deploy/registry/README.md) and [the registry runner](../../deploy/registry/run-bench-tests.sh). Keep the encrypted MariaDB connection, private Redis, audit key and anchor private to this new site. Use the current code checkout in the image. Mount this checkout's tests read-only at `/project/tests`. Copy `tests/registry/bench_acceptance.py` to `/tmp/registry_bench_acceptance.py` in the application container. Do not attach the hosted QA runner.

Start with the registry runner's disposable site creation environment and secrets, before its HTTP checks. The following commands run as the Frappe user from the bench directory in the application container. Stop on the first error. Run once on an empty installation.

```sh
set -eu
umask 077
site=registry.localhost
fixture() { (cd sites && ../env/bin/python /tmp/registry_bench_acceptance.py "$@" --site "$site"); }
fixture create-site
bench --site "$site" set-config -p open_practice_practicelab 1
bench --site "$site" install-app open_practice
bench --site "$site" set-config -p registry_bench_acceptance 1
mkdir -m 700 /home/frappe/registry-audit-anchor
fixture configure-audit --anchor-dir /home/frappe/registry-audit-anchor
bench use "$site"
fixture seed --sites-path "$PWD/sites" --idle-expiry 00:15
bench --site "$site" execute open_practice.patches.bind_registry_practices.execute
bench --site "$site" migrate --skip-search-index
fixture setup-binding --sites-path "$PWD/sites"
practice=$(env/bin/python -c 'import json; print(json.load(open("/tmp/registry-bound-scope.json"))["practice_id"])')
bench --site "$site" set-config open_practice_portal_schedule "$practice"
bench --site "$site" set-config open_practice_flutter_portal "$practice"
cd sites
export PYTHONPATH=/tmp
../env/bin/python /project/tests/portal_installed/seed.py
../env/bin/python /project/tests/portal_installed/access.py
../env/bin/python /project/tests/portal_installed/enroll.py --check
../env/bin/python /project/tests/portal_installed/enroll.py
../env/bin/python /project/tests/portal_installed/capacity.py --check
../env/bin/python /project/tests/portal_installed/capacity.py
```

To upgrade an existing fixture that has cancellation rights and no pending registrations, start with the two enrollment commands. They rehearse and then save seven synthetic registry residents, three contracted local ALFs, later Mondays, explicit household move rights and acknowledgment permissions on existing fixture rosters. Repeat enrollment leaves the records unchanged.

The two capacity commands work on an enrolled fixture before its first Monday. They rehearse and then add a Willow Court publication for Shift, one synthetic clinician without a portal login, the contracted Cedar Grove roster and five Tuesday requests. Existing registrations, visits, requests and coverage remain in place. Repeat setup makes no additional changes.

The four random passwords are in `/home/frappe/portal-access.json`, mode 0600. Keep this file outside the source tree and logs. This replaces only the four synthetic fixture credentials. The seed uses next Monday for family scheduling and three weeks of rounds. Use a new disposable site for a new calendar.

## Serve the client

From the code checkout, use Flutter 3.50.1 with the cached dependencies and a private, empty output directory in `PORTAL_WEB`. The normal demo build stays on its original transport.

```sh
set -eu
mkdir -p "${PORTAL_WEB:?}/flutter"
cp tests/portal_installed/login.html "$PORTAL_WEB/"
(cd apps/patient_portal &&
 flutter pub get --offline --enforce-lockfile &&
 flutter build web --no-pub --release --no-web-resources-cdn --base-href /flutter/ --dart-define=OPENPRACTICE_FRAPPE=true)
cp -R apps/patient_portal/build/web/. "$PORTAL_WEB/flutter/"
```

Run the application under the network alias `application`. From its bench `sites` directory, substitute the private proxy address in `PROXY_IP`. Trust only that proxy.

```sh
../env/bin/gunicorn --workers 2 --forwarded-allow-ips "${PROXY_IP:?}" --bind 0.0.0.0:8012 frappe.app:application
```

Mount [nginx.conf](nginx.conf) at `/etc/nginx/nginx.conf`, the output at `/tmp/portal-web`, and the local certificate and key at `/run/registry-tls/server.crt` and `/run/registry-tls/server.key` in the proxy. Mount them read-only. Use a certificate for 127.0.0.1. Publish only the proxy, for example `127.0.0.1:19443:9443`. Leave the database, application and cache private. Never trust a local development CA system-wide for this test.

## Check the installation

Run [browser.py](browser.py) in the isolated Playwright image with Chromium at `/usr/bin/chromium`, sharing only the proxy's network namespace. Mount this directory at `/check`. Pipe the private JSON file on standard input. The check accepts the self-signed certificate only inside the local browser context and restricts requests to the fixed loopback origin.

```sh
python /check/browser.py --fresh < /private/portal-access.json
python /check/browser.py --review < /private/portal-access.json
python /check/browser.py < /private/portal-access.json
```

The first run creates records, confirms appointments and submits Pine Lodge requests. Run it once on an empty fixture. The second command checks the review screens, including alternate dates, fixed publication and the two-clinician plan, and backs out of each decision. It requires the unchanged family appointments, an undated A1 and outstanding Pine Lodge demand. The last command runs the original saved-state check.

To exercise the final decisions while preserving the walkthrough, run the following in the disposable application container from the bench's `sites` directory immediately after the fresh browser exercise.

```sh
PYTHONPATH=/tmp ../env/bin/python -B /project/tests/portal_installed/changes.py
PYTHONPATH=/tmp ../env/bin/python -B /project/tests/portal_installed/appointments.py
PYTHONPATH=/tmp ../env/bin/python -B /project/tests/portal_installed/team.py
```

All three commands use local test actors in transactions that refuse commits. The first cancels two appointments, replays the command, chooses, moves and adds dates, then accepts the proposed Fridays. It rolls back and compares the saved appointments, request lists, coverage and calendar revision. The second moves two family appointments, books three residents, verifies protected provider time, acknowledges two visits across shifts, checks replay and compares the original Desk and portal records after rollback. The third checks alternate dates, a competing fixed-shift confirmation, simultaneous provider reservations and pending overflow. The browser test separately verifies authentication. Run before the fixture's first shift and before editing its records.

The synthetic regression suite and the eleven release cases remain separate checks. This installation does not certify a release, external identity enrollment, clinical data exchange, multi-provider routing, reimbursement, or production readiness.
