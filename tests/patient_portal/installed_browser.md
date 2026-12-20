# T026 on the isolated Frappe bench

Use a fresh two-practice Frappe 16 acceptance site with the same code revision
as the tests. The harness uses the seed, audit anchor, TLS proxy and synthetic
registrars from `deploy/registry/run-bench-tests.sh`. Run once after seeding
and migration. Use a separate site from `installed_recovery.py`.

The local runner creates a random `openpractice-registry-t026-` prefix with
`-bench`, `-proxy` and `-browser` containers. Keep the Docker network internal.
The proxy and browser share the bench's network namespace. Publish no ports.
The runner owns the cleanup trap for those containers, Redis, MariaDB, the
network, volumes, certificate files and browser profile.

## Setup

### Database checks

On a fresh disposable site, run the registry harness's `verify_storage` setup
before loading synthetic portal records. It converts legacy Frappe tables to
InnoDB and verifies encrypted tablespaces. Apply the same setup to a separate
HealthLinc fixture when present. Never point this harness at an existing site.

The controller checks the openPractice database session and schema before
seeding, before browser access and after the browser finishes. It requires
TLS 1.2 or 1.3, secure transport, forced table encryption and InnoDB for all
base tables. A fresh site must have no `t026_` objects. The completed fixture
must have 24 base tables and the `t026_money` view.

For storage evidence, repeat the registry metadata checks after browser exit
on both sites **without** a conversion step. Compare all base tables with
InnoDB totals and all dictionary entries with active encryption and key
versions. Include the newly created portal tables. The controller checks
the application connection and storage policy only. Keep the privileged
tablespace check in the disposable registry harness.

### Browser setup

1. Verify the installed app manifest before adding any test hooks. Keep
   `registry_bench_acceptance` enabled only on `registry.localhost`. Use the
   bench helper already copied as `/tmp/registry_bench_acceptance.py`.
2. In the bench container copy `installed_recovery.py`, `t026_store.py` and
   `t026_control.py` from this folder to `/tmp/`. After any companion site
   setup and before starting workers, run `bash t026_host.sh "$bench"`
   from this folder. This installs a separate test app for this site and
   sets `open_practice_portal_host_app` to `t026_host`. The script confirms
   the site manifest and checks that the openPractice package contains no
   test binding. Use the option below only for the separate registrar
   comparison. Keep this synthetic app off shared and live sites.
   The app supplies the portal and guest screen at
   `/api/method/open_practice.patient_portal.web.screen`. To mount it on
   this disposable bench, set `OPEN_PRACTICE_PORTAL_SCREEN=1` on the
   web worker and run
   `bench --site registry.localhost set-config open_practice_portal_screen 1 --parse`.
   Keep the worker flag off by default. The guest entry needs neither the
   patient sign-in flag nor a patient account. The test binding supplies
   the isolated storage, practice grants, owner services and disclosure audit.
   Before starting any browser mode, configure the two fictional phone
   numbers for this disposable site. The public help shown by this
   fixture belongs to practice A. Use only the supplied test numbers.

   ```sh
   bench --site registry.localhost set-config open_practice_scheduling_phone '+1 (720) 555-0130'
   bench --site registry.localhost set-config open_practice_billing_phone '720.555.0131'
   ```

   Check the visible numbers and both phone targets on the normal and
   unavailable pages without placing calls. A missing or invalid number
   must show its own unavailable message and leave the other action usable.

3. Before starting the web workers for the default and `--patient-first`
   runs, set the synthetic HealthLinc destination on the disposable site.
   This is a separate site setting from the scheduler. The test browser
   uses this address only inside the private network.

   ```sh
   bench --site registry.localhost set-config open_practice_healthlinc_url https://healthlinc.example.test/app
   ```

   Use a static HTTPS destination without credentials, a query or a
   fragment. A missing or invalid setting omits the link. Practice help,
   booking and guest tasks remain available.

4. From the bench directory run the following server, then start the normal
   registry HTTPS test proxy on loopback port 8443. Serve the pinned app's
   built Flutter files at `/assets/open_practice/registry_staff/` on the same
   proxy. Preserve the build marker exclusion. Use JavaScript and WASM MIME
   types. Record the SHA-256 of `main.dart.js`.

   ```sh
   env/bin/gunicorn --chdir sites --pythonpath /tmp --bind 127.0.0.1:8000 --workers 2 --timeout 70 frappe.app:application
   ```

5. The browser container needs Chromium at `/usr/bin/chromium`, Playwright
   at `/opt/isolated-pw/bin/python` and `t026_browser.py` under `/tmp/`.
   Give its temporary Chromium home an NSS profile trusting the one-day
   registry acceptance CA. Preserve certificate checks. Pass only the
   disposable fixture password through `-e REGISTRY_TEST_PASSWORD`. The
   browser requires no access to the database, audit material or Docker.
6. From this folder on the Docker host, use the same Docker context as
   the site runner and run the relay under the runner's cleanup trap.

   ```sh
   timeout 260 python3 -u t026_bridge.py "$bench" "$browser"
   ```

### Installed Keycloak sign-in

For the full patient-first journey, use the isolated realm instead of the
fixture password in step 5. Keep the HealthLinc companion and private SMTP
receiver in the run. Preserve the existing storage and disclosure checks.

1. Add `"$bench-keycloak"` to the runner's cleanup trap before starting it.
   The site binding from browser setup supplies the site check, synthetic
   identity configuration and view selection. The app now owns the three GET
   methods in `open_practice.patient_portal.sign_in`. The portal client returns
   to `/api/method/open_practice.patient_portal.sign_in.callback`.
   Opt in on the application worker with `OPEN_PRACTICE_PORTAL_SIGN_IN=1`
   and run `bench --site registry.localhost set-config open_practice_portal_sign_in 1 --parse`
   on this site. The worker registers no portal sign-in methods by default.
   Each request requires the site flag, HTTPS, the site's controller,
   the configured origin and the fixed portal return. Keep site configuration,
   secrets, actors and grants out of the route module. The site must resolve
   its own controller for every request.
   Open the entry page and check the title, heading and exact sign-in link.
   Check HTTPS, no storage and no referrer on both entry and return.
   The fixture sets the public registration in the site's
   `open_practice_portal_keycloak` mapping. Its only fields are `origin`, `issuer` and `client`.
   Each request resolves `PortalLogin.for_site(admit_user=...)` in the installed host.
   The host supplies the private reader to `PortalEntry` and checks grants separately.
   Register the exact callback above and the post-logout return to
   `/api/method/open_practice.patient_portal.sign_in.entry` under this origin.
   The login adapter handles code exchange and session identity. Changing the configured client or callback requires a
   fresh sign-in. No default portal route or practice grant is installed.
   Set `bench --site registry.localhost set-config t026_keycloak 1 --parse`.
2. Include `t026_keycloak.conf` in the TLS proxy's HTTP block. Keep the
   disposable certificate's localhost DNS name and 127.0.0.1 IP address.
   Set both `REQUESTS_CA_BUNDLE` and `SSL_CERT_FILE` to the test CA at
   `/tmp/registry-ca.crt` for the application worker. Keep certificate
   verification enabled.
3. Start the isolated Chromium container with `-e T026_KEYCLOAK=1` and
   omit `REGISTRY_TEST_PASSWORD`. From this directory, run the following
   after the proxy is ready. Preload the pinned Keycloak 26.8.2 image.
   The realm has five temporary subjects and no direct password grant.
   The fixture generates and transfers its credentials over private pipes.

   ```sh
   bash t026_keycloak.sh "$bench" "$browser"
   python3 -u t026_bridge.py "$bench" "$browser" --installed-healthlinc --patient-first
   ```

   After closing the companion tab and refreshing the appointment, sign
   out locally. Both the immediate response and the guest page in a fresh
   tab must show the two phone links without a HealthLinc link, appointment,
   visit history or balance. Complete Keycloak sign-out. Sign in again and
   open the record. Check the same booking and visit identifiers, the
   confirmed appointment and the restored companion link. The guest-first
   run uses keyboard input here and the patient-first run uses touch.
4. Require seven verified HTTPS callbacks with `--installed-healthlinc`.
   The first patient signs in three times, including once after the
   HealthLinc return and confirmed Keycloak sign-out. The ordinary full
   journey without that option has two first-patient sign-ins and six
   callbacks in total. The registrar, second patient, other registrar
   and facility member sign in once each. The last two have no grant at this practice.
   The patients have different Keycloak subjects even when invitations
   reach the same contact. Check the record is withheld before independent
   verification, then verify revocation and assisted recovery.
5. Retain only aggregate results. Remove the entire isolated run including
   the realm, temporary client material and browser profile. Keep integrated
   acceptance pending for the actual deployment and delivery configuration.

### Separate registrar and patient sign-in on one realm

The default isolated journeys use one client. To compare two clients,
keep the same synthetic users, practice grants and journeys, and start
with a new disposable site. Use the following changes together.

1. Use `bash t026_host.sh "$bench" --staff-comparison` in place of the
   regular test app install to include the extra registrar callback. Before launching the worker, run
   `bench --site registry.localhost set-config t026_split_clients 1 --parse`.
2. Add `-e T026_SPLIT_CLIENTS=1` alongside `-e T026_KEYCLOAK=1`
   when creating the browser container.
3. Use `bash t026_keycloak.sh "$bench" "$browser" --split-clients`.
   Append `--household` or `--staff-only` for the corresponding
   fixture. Keep the normal bridge arguments for the journey.
4. Check the requested client, its one fixed return and the completed
   browser callbacks. In the full run two registrars use the staff
   client. Both adults and the facility user share the other client
   for four returns, or five with `--installed-healthlinc`. In the
   household run expect two staff returns and
   four patient returns, including two after changing users.
   Count a returned sign-in separately from permission to open a view.
   The practice still grants staff authority, verifies patients and
   assigns facilities. Record counts only.

The registrar fixture exercises the packaged portal login adapter.
The practice-admin signup callback is a distinct workflow. Both client registrations
and the registrar callback are disposable test inputs. This comparison
leaves the hosted client choice open.

### Practice administrator and portal users on one site

On a new disposable site, add `--add-host keycloak.test:127.0.0.1` when starting the
bench and include `DNS:keycloak.test` on the test certificate. Serve the installed
app's `public/onboarding` directory at `/assets/open_practice/onboarding/`.
Use the separate-client setup with `--split-clients --native-staff` on
`t026_keycloak.sh`. Do not mount the test registrar callback for this mode.

Configure the private site before running the bridge. Set `host_name` to
`https://127.0.0.1:8443`, `open_practice_keycloak_issuer` to
`https://keycloak.test:9444/realms/portal-test` and
`open_practice_keycloak_client` to `openpractice-t026-staff`. Set
`open_practice_practicelab`, `open_practice_keycloak`,
`open_practice_staff_sso_only`, `t026_keycloak`, `t026_split_clients` and
`t026_native_staff` to integer 1. Use the temporary staff client file as the
source for the site's private client setting inside the disposable bench.
Keep the public signup flag off.

Run `python3 -u t026_bridge.py "$bench" "$browser" --native-staff`.
The existing administrator uses the real Work email and Next flow to reach
New Practice. The patient still needs practice verification. A facility
representative sees one resident only while assigned. Repeat the admin
page load in its original browser context. This checks sign-in coexistence
only. Run the registrar invitation and recovery journeys separately.

### Sign in an existing member before inviting a patient

Use a fresh disposable site for each row. Follow the native practice administrator
setup above, including the private staff client setting and fixed callback.
Keep signup closed and omit the test registrar callback. Enable the installed
staff invitations on the worker and site, then set
`open_practice_portal_native_staff` to integer 1 on the site. Use
`T026_NATIVE_REGISTRARS=1` in the browser alongside the Keycloak and split
client options. Keep patient sign-in off for both staff-only rows. These native registrar
runs omit the patient client, its private file and the portal registration.
The registrar signs in at the existing staff entry point.
The test realm must support pushed authorization requests. Check the browser
redirect has only the staff client ID and an opaque request reference.
Verify the work email is prefilled at Keycloak. Record only the assertion
result. If the push fails, require a retry without a redirect containing
the email.

| Realm arguments for t026_keycloak.sh | Bridge argument |
| --- | --- |
| `--split-clients --native-registrars --household` | `--household` |
| `--split-clients --native-registrars` | `--delivery-timeout` |
| `--split-clients --native-registrars` | `--no-healthlinc` |
| `--split-clients --native-registrars` | `--idle` |
| `--split-clients --native-registrars` | `--idle-default` |
| `--split-clients --native-registrars --staff-only` | `--account-free` |
| `--split-clients --native-registrars --staff-only` | `--contact-window` |
| `--split-clients --native-registrars` | `--installed-healthlinc` |
| `--split-clients --native-registrars` | `--installed-healthlinc --patient-first` |
| `--split-clients --native-registrars` | `--cancellation` |
| `--split-clients --native-registrars` | `--claim-rehearsal` |

For [the short interval](#idle-expiry-on-a-fresh-disposable-site) and
[the full interval](#full-idle-interval), use a separate site for each.
Expect the same registrar to sign in twice through Work email and Next,
once before inactivity and once afterward. Verify four patient sign-ins.
Count completed sign-ins separately from distinct users.

Repeat `--no-healthlinc` on two fresh sites with the same staff and patient
sign-in settings. Follow [the destination checks](#checking-visit-help-and-the-healthlinc-destination)
for the missing and relative addresses. Expect one registrar and one
patient sign-in on each site.

Run both payment orders with the installed synthetic HealthLinc site and
the local payment simulator. Each registrar must see only their own practice.
The registrar from the other practice must receive 403 on the first
practice's portal. Keep the claim rehearsal local with synthetic acknowledgments.

The site creates an existing practice membership for each named registrar
independently of their registry grants. Check Work email, Next, Keycloak
and My Practices with the correct practice and no New Practice link.
The staff callback retains only the identity digest and sign-in scope for
the portal. The binding reads `current_native_staff` on every staff request.
Patients use the portal return. The account-free journey signs in only
the registrar. Keep this isolated configuration off shared sites.

### Shared mailbox and delivery recovery with Keycloak

For the shared mailbox, create a four-person realm on a fresh site.
Each registrar signs in once. Each adult signs in twice.
Only the portal client needs the fixed post-logout return to
`https://127.0.0.1:8443/api/method/open_practice.patient_portal.sign_in.entry`.
The disposable realm registers this separately from the sign-in callback.
Before the first booking, give the second registrar a separate in-person
verification grant. Confirm the view shows only the pending patient and
the activation form. Withdraw the grant before submission and check the
patient is still pending. Grant it again, verify the patient, then withdraw
it and check the verifier can no longer use that view. Confirm one proof
in the audit under the second registrar and two prepared responses.
The verifier checks the existing spouse in the registry. Confirm that
this role alone cannot issue a portal invitation. Grant the second
registrar contact resolution and invitation authority for this office.
The original registrar may see status but cannot confirm the second
registrar’s preview. Verify one delivery, both staff identities in the
audit and separate staff verification before access. Withdraw the second
issuer’s authority and confirm registry read still works.

After the simulated payment, sign out both adults on their respective devices
using the header button. Confirm a new tab on each browser shows the guest code
page before leaving openPractice to finish sign-out at Keycloak. Confirm both
returns to the portal sign-in page. Sign each adult in on the browser the
other just used. Open each record independently. The first patient must still
see the receipt, and the second only their own statement and no appointment.
Revoke the second adult's portal access. The guarantor relationship and
the first adult's appointment and receipt must remain intact.

```sh
bash t026_keycloak.sh "$bench" "$browser" --household
python3 -u t026_bridge.py "$bench" "$browser" --household
```

On another fresh site use the default realm for the two simulated
delivery failures. Only the registrar and first patient sign in. Check
that neither invitation was sent. On the first patient return, stop the
view after its database write. Expect a 403 with a fresh sign-in action,
no new saved view and no patient access. Retry in the same browser.
One view should persist. Assisted activation still requires independent
verification. Count the held return separately from successful sign-ins.

```sh
bash t026_keycloak.sh "$bench" "$browser"
python3 -u t026_bridge.py "$bench" "$browser" --delivery-timeout
```

The default realm also supports cancellation, claim rehearsal and the
missing HealthLinc destination with the same pair of sign-ins. Idle tests
use two registrar and four patient sign-ins across browser contexts.
Only the full journey checks the facility member without an assignment.

### Keycloak registrar for guest-only journeys

Use the same private TLS and browser setup on a fresh site for each run.
For the account-free case, create only the registrar in the disposable
realm. Keep patient enrollment off. If a screen-reader container replaces
the browser, set `T026_KEYCLOAK=1` on that final container too and run the
realm setup after the replacement.

```sh
bash t026_keycloak.sh "$bench" "$browser" --staff-only
python3 -u t026_bridge.py "$bench" "$browser" --account-free
```

Repeat on another fresh site with `--contact-window` on the bridge.
Expect one verified registrar callback per run. Verify that no patient
user, invitation or active portal grant exists, and that the guest never
needs to sign in. The full patient journey above keeps all five users.

### Installed companion on two disposable sites

For PP-07, run the full workflow with `--installed-healthlinc`. In this
mode only the 503 outage uses a browser stub. Both successful launches
go to the installed HealthLinc page. Never point this at a shared site.

1. Use the isolated bench image containing HealthLinc
   `8c9b6f8c5d5d1becaa44c7c73dd78a42eb4f8cb5`. Copy the three
   `t026_healthlinc.*` files into the temporary runner directory. Generate
   `health.sha256` there from the pinned HealthLinc source. The setup
   checks the manifest digest and the installed files.

   ```sh
   rev=8c9b6f8c5d5d1becaa44c7c73dd78a42eb4f8cb5
   git -C "$healthlinc" archive "$rev" -- healthlinc contracts |
     tar -xf - -C "$empty_source_dir"
   (cd "$empty_source_dir" && find healthlinc contracts -type f -print0 |
     LC_ALL=C sort -z | xargs -0 sha256sum) > health.sha256
   ```

2. After the primary migration and before starting web workers, run
   `bash t026_healthlinc.sh "$bench"`. The script creates the companion
   under the registry test harness's reserved recovery name. Use a
   separate run from any restore. Run `verify_storage` for the companion
   as well. Include `DNS:healthlinc.example.test` in the temporary
   certificate and insert `t026_healthlinc.conf` inside the test proxy's
   `http` block. Keep both HTTPS listeners private.
3. Copy the browser and bridge unchanged. Configure the `/app` destination
   from step 3 of browser setup. Under the original cleanup trap, run
   `timeout 540 python3 -u t026_bridge.py "$bench" "$browser" --installed-healthlinc`.
   Append `--patient-first` on another fresh bench for the reverse checkout
   order. The test browser resolves the synthetic name on loopback only.
4. Require the signed-out intake page through a 302 followed by 200 over
   TLS. Verify Enter and touch, no referrer or opener, and return to the
   same visit and help fragment. Do not follow the sign-in link. Compare
   the two `STATS health_*` snapshots. User counts must match, with zero
   website patients, drafts and telemetry. Verify the storage metadata
   again and let the runner clean up both sites.

The browser counts storage and checks its diagnostic text and URLs for
synthetic markers. It records only counts. These checks do not establish
cross-site authentication, app association or hosted acceptance.

### Idle expiry on a fresh disposable site

Append `--idle` to the relay command for a separate run. Use a new site
and the standard cleanup trap. The controller saves the original Frappe
System Settings interval, uses the registry fixture to set one minute,
then restores and verifies the original interval on exit. Require both
the result and the `STEP IDLE RESTORED` confirmation. Allow at least
63 seconds for the real clock interval in addition to the browser steps.

The staff list, a patient acknowledgment form and a calendar form remain
idle while a separate patient browser refreshes after 39 seconds. Require
three denials after the deadline, no download or new disclosure, unchanged
booking and audit, and an active patient who can still refresh. Verify
both guest flows stay independently usable and fresh staff and patient
sign-ins open the original records. This exercises the underlying Frappe
idle setting, independently of the portal view's 900-second lifetime.

### Full idle interval

Run the same relay on a separate fresh site with `--idle-default`. Allow
1,200 seconds for the relay. This mode reads the standard 900-second
interval and leaves System Settings unchanged. Keep the guest instruction
and payment views open and idle along with the three authenticated views.
The active patient refreshes at nine minutes. After at least 903 seconds
all five idle actions must return practice assistance without a new
disclosure, appointment change, acknowledgment, checkout or download.

The active patient must still see the appointment. From the signed-out
start screen, use the original, still-valid guest links. One visit
acknowledgment must succeed and only the authorized amount may appear.
Verify fresh staff and patient sign-in and the unchanged 900-second policy.
This exercise samples the next request after inactivity. It does not
measure when already displayed information leaves the screen.

### Invitation handoff timeout

Run the relay on a fresh disposable site with `--delivery-timeout`. The
controller interrupts two synthetic email handoffs after the local inbox
insert, before commit. Patient detail and Flutter search must both show a
stopped attempt on reload, with no inbox rows or successful sends.
Confirm a new in-person handoff. The patient still needs independent
practice verification before opening the record. This mode uses no
external sender. It does not simulate a message already accepted by a
remote provider or replace the separate lost-response test.

## Results

Require zero exit status and a single `RESULT` record. The relay passes only
synthetic test controls and replies between two private pipes. The test never
prints invitation or guest credentials. No control method is exposed over HTTP.
The isolated inbox accepts a sealed message in the same transaction as its
issuance. Reading again before acknowledgment must return the same delivery.
Acknowledgment clears its payload.

A single-use interruption marker is written only by the local controller.
A failed commit must roll back the associated changes. An interrupted
response after commit must leave those changes visible on the next request.
The independent process-exit checks remain in `installed_recovery.py`.

The staff identity and office grant come from this bench. A separate
authenticated synthetic account represents the HealthLinc subject. No actual
identity-provider redirect, email, text message or financial settlement
occurs. Documents, bills, offerings and delivery are fixtures. This command
cannot qualify a hosted service or grant facility access.

## Checking both scheduling views

The synthetic practice publishes 15-minute in-person appointments in Denver
clinic time. The staff browser posts the first booking to the registry API
before the patient has portal access. Its retry returns the same occurrence.
The signed-in patient's second booking uses the same appointment service.
The test correlates the opaque portal thread with the staff appointment
using the installed database and compares the returned ID with the real
Flutter staff view. It checks the clinician and site, interrupted commits,
a repeated POST, a failed and successful move, pending and approved
cancellation, and a stale check-in. Keep the cancelled occurrence for history.
The portal staff review screen adjudicates the request. Refresh the standard
staff schedule to check active sessions.

On the disposable site only, run
`bench --site registry.localhost set-config open_practice_portal_schedule synthetic-qa-practice-a`
before starting the web workers. The profile uses one 15-minute capacity pool
per patient or clinician in this practice. The portal attaches exact published
staff bookings on the patient's first authenticated schedule read. Unpublished
visits still occupy capacity. No automatic publication or duration inference
is enabled for other practices.

Keep two HTTP workers available. The controller holds the practice row and
checks MariaDB for both queued writers before releasing it. The patient tries
to move a clinic visit while staff book a different patient for telemedicine
at an ALF five minutes later. Check each order, including an interrupted move
and retry. Check a pending cancellation still blocks the same staff request
and approval releases it. After the move, confirm the stale arrival link
can no longer display the old visit. The replacement needs its own acknowledgment
and stays usable after revocation of protected access. This fixture covers
only standard quarter-hour visits.

### Calendar when a clinic visit moves

On a fresh seeded site, run
`timeout 540 python3 -u t026_bridge.py "$bench" "$browser" --cancellation`.
The patient downloads the original 10:00 appointment by keyboard and touch.
Staff decline an initial cancellation. The patient moves the visit to 11:00,
downloads it again, then requests cancellation and downloads the pending
appointment. Each file must contain one neutral 15-minute event for Demo
clinic. Compare both UTC timestamps and the Denver description to the
Desk date and slot. All four files must use the same calendar UID.

After staff approve cancellation, an earlier page must receive a refusal
without a download. The refreshed record must have no calendar button.
Expect four calendar audit events and four matching registry disclosures.
Only counts and outcomes belong in the report. Delete each temporary file
after reading it and keep its UID out of the report.

## Checking balances and existing documents

The disposable owner exposes two synthetic balances through a local database
view. One is restricted. The other starts at $15.40. A second statement
covers more than one patient and must stay hidden. Download the authorized
statement twice and verify the issue record is unchanged. Withdraw the feed,
check billing help and continued schedule access, then restore it. A corrected
$12.75 statement supersedes the first one. Before issuing another link, try
the old download and both old payment forms. Expect no checkout.

Use the current guest payment link during portal disablement. Reopen the
protected portal and verify pending status. The protected action must reuse
the pending checkout. Confirm twice through the isolated processor. Verify
one payment, one receipt, an authorized zero, the unchanged original issuance
history and the existing corrected statement. No processor traffic leaves
the site. The owner feed is a fixture, including its outage and correction.

## Checking visit help and the HealthLinc destination

Run `--no-healthlinc` on two fresh sites. On the first, omit
`open_practice_healthlinc_url`. On the second, set it to the incomplete
address `/intake` before starting the web workers. The link must be absent
on both sites. Verify that the two phone links work by keyboard and that a
signed-in patient can book, reschedule and refresh the same visit thread.

For the default and `--patient-first` runs, use the configured synthetic
address from the setup instructions.

On the 360-pixel patient page, use the initial skip link, Enter and Tab to
reach the two practice phone actions and Open HealthLinc. Intercept the
synthetic destination inside the browser. Return a local web page on the
keyboard launch and a simulated outage on the touch launch. Require the
same fixed destination each time with no referrer, opener or cookie.
Confirm the visit, practice contacts and refresh still work. No external
request is needed. Repeat phone navigation after protected access is revoked.

Open the same patient's visit in two tabs before a guest acknowledges the
instructions. Follow View visit tasks by keyboard and touch. Check focus on
the correct visit heading. After guest completion, refresh one tab and check
for the completed message with no repeat button. Submit the earlier form and
check polite status, one completion and the original guest actor. Moving the
visit must show a new task. In the household run, complete the task as the
patient, retry from an earlier tab and check the completed state on reload. Browser focus
and markup do not establish physical screen-reader or app association results.

## Invitation lifecycle

The test uses the installed portal's staff list and detail pages. The separate
Flutter Session Desk supplies appointment readback. A second registry patient
shares the first patient's permitted email, with distinct synthetic sign-ins.
Verify the masked confirmation and sent state from both entry points.
A pending reference alone cannot open the record. A replacement invalidates
both the first invitation and its pending verification. Revoke the outstanding
invitation without affecting a verified sign-in. Check full access revocation
separately.

The private controller freezes only the portal's business clock. Test presentation
one second before the 24-hour deadline and refusal of presentation and activation
at the deadline. The clock does not affect login, delivery or transport.

Apply the registry's no-email instruction between confirmation and dispatch.
Recheck the held preview. Neither action sends a message. Test assisted recovery
using a sealed, single-use private handoff outside the inbox, followed by an
independent staff verification. Check the original actor, patient, timestamp,
channel and disposition in the synthetic audit. The controller does not print
an invitation or identity proof. This test does not exercise real delivery or
a live identity provider.

### Registry staff controls in the isolated build

Use the pinned offline staff build. For the disposable site only, add
`--dart-define=OPENPRACTICE_PORTAL_INVITATION_METHOD=open_practice.patient_portal.staff.invitation_v1`
to the Flutter web build and serve it in the registry asset mount.
The earlier boolean `OPENPRACTICE_SYNTHETIC_PORTAL` no longer selects a
method. Leave the method unset for ordinary builds.

The build accepts a dotted Python method under `open_practice` ending in
`.invitation_v1`. It constructs the request under the current site's
`/api/method/` path. The setting takes neither a URL nor credentials.
An unset or invalid method hides the controls and blocks both invitation
call paths before sending a request. Check that search and record reads
still use the registry API.

The application supplies an authenticated POST method. To exercise it on the
disposable site, set `OPEN_PRACTICE_PORTAL_INVITATIONS=1` on the worker and
run `bench --site registry.localhost set-config open_practice_portal_invitations 1 --parse`.
Use the isolated Keycloak binding in `portal_site.py` with a separate staff
client for these checks. Its `invitation_controller()` supplies the trusted
HTTPS origin, practice, office, principal reader and portal factory. It must
share the registry transaction. The portal connection defers commit to the
registry response and leaves authorization, disclosure and audit checks on.
The staff endpoint is independent of patient sign-in and guest access.
Leave it disabled elsewhere. A hosted build needs accepted bindings and
an approved delivery service.

The staff search row and current patient record use the same signed-in
registry request, practice lock, portal invitation owner and local inbox.
The browser issues from search, checks the masked destination, opens the
record in a second tab, and replaces the invitation. The first tab must
refresh before it can revoke the replacement. The pending proof is retired
when staff revoke the invitation in the record. With email restricted,
the staff member can preview an in-person handoff without dispatching it.
Reload the search to check the final state. Retain only counts and results.

For the grant check, withdraw assisted authority during an email confirmation.
The email confirmation remains valid. Withdraw invitation authority and verify
that search still finds the patient but omits invitation controls. Restore
authority before attempting dispatch from the older screen. Repeat the
withdrawal and restoration with a confirmed in-person handoff and assisted
authority. Both old dispatches must require a refresh and deliver nothing.

On the detail test day, the staff API includes two telemedicine bookings
for the other patient at the assisted living facility. Check both against
the independent fixture snapshot. The selected patient view should show
only that patient's clinic session and its available actions.

### Business audit on the disposable site

The controller checks each portal row against the primary synthetic patient,
practice and office. It checks staff against the seeded roster binding and
validates the other actor labels, actions, outcomes and time bounds. Prior
events must still be present at each subsequent snapshot, including any
repeated events within the same second. Only aggregate counts with known
labels cross the controller boundary.

Check those counts with the browser results for interrupted writes, booking
replay, the cancellation decision, stale billing operations, held delivery,
guest completion and duplicate processor confirmation. The patient and guest
actors describe roles. This fixture does not establish individual attribution
for those roles, an audit of every refusal, or independent anchoring of the
portal table. The registry anchor covers the registry journal separately.

Run the bridge a second time on a fresh fixture with the final argument
`--patient-first`. The default run starts checkout through the guest link.
The second run starts it in the verified portal and retries through the
guest link while protected access is off. In both orders, interrupt before
commit and again after commit. Verify one pending checkout attributed to
the originating role, no receipt before confirmation, and one posting and
receipt after repeated synthetic confirmation.

### Never-enrolled patient

Use a new fixture and pass `--account-free` to the bridge. The controller
omits both patient sign-ins and disables protected access before staff book
the visit. No patient invitation, pending proof or account may appear.

From a native staff booking, open patient detail twice. The same published
appointment must support one visit thread without a prior patient login.
Revoke and replace each guest link. Complete the first instruction as a
guest and the revised instruction with staff assistance. Retries from the
other screen must preserve the first actor for each version. Confirm that
acknowledgment alone leaves the booking scheduled and creates no checkout.
Before acknowledging, open the same task in a second tab with Resume
previous task. Submit both open forms. Require a single guest completion
and a single audit event. Repeat with Pay now before confirmation. Check
for one pending checkout and no receipt. After two synthetic confirmations,
refresh both tabs. Each must show no payment due and no Pay now button.
Require one posting and one receipt.

In both account-free runs count requests from each guest browser context
including new tabs. Every request must use the guest screen. No guest
request may open sign-in, Keycloak or HealthLinc. Run the registrar through
Keycloak separately. Keep only aggregate counts.
Use the staff desk to record arrival and verify that pre-visit actions end.

### Contact restrictions and deadlines

Run the bridge with `--contact-window` on another fresh account-free site.
Only the fixture advances its own portal clock. Issue both links 25 hours
before the scheduled visit and check the last valid second and the exact
24-hour deadline. Confirm expired actions create no acknowledgment or checkout.

Use the registry to restrict email, then text. For each channel verify the
attempted replacement is held, the inbox receives nothing and the old link
remains unusable after delivery is allowed again. Staff must still be able to
record the acknowledgment during the email hold.

Revise the instructions and send new links one hour before the visit. Check
the final second before the visit, then submit both the guest and staff forms
at the exact start. Neither may complete the revised task. The independent
payment view must remain available. No checkout, receipt, patient enrollment
or Session Desk change is expected.

## Replacement visit through synthetic billing

Use a fresh disposable site on the internal test network with outbound
delivery off. Install the matching `src/claimlab` with `src/open_practice`.
Run `timeout 540 python3 -u t026_bridge.py "$bench" "$browser" --claim-rehearsal`.
Allow two minutes for worker configuration caches to expire. Discard the
site and private fixture files after the exercise.

A verified synthetic patient moves the 10:00 clinic booking to 11:00 in
Chromium. Use the staff session and installed Desk API to advance the
replacement. Confirm that the cancelled visit, an incomplete visit and
unsigned mock documentation cannot create a billing case. Finalize the
mock fixture and prepare twice. Verify one case, one frozen Meds Rx test
837P and one restricted snapshot for the replacement. Replay each synthetic
999 and 277CA twice and read back the same digest and two correlated reports.

The example roster, clinician, POS 60 and upload reference are local test
inputs only. This exercise does not connect to openChart or Novitasphere.
It cannot establish payer approval, portal delivery or live settlement.

## Invitations and guest messages on the disposable bench

To verify email receipt, include `t026_mail.py` and `t026_mail.sh` from
this directory. Use the pinned Mailpit image locally. Before starting
web workers on the fresh internal bench, add `"$bench-mail"` to the
existing cleanup trap before the bench container and run
`bash t026_mail.sh "$bench"`. Publish no ports. The receiver shares the
bench network namespace and keeps its database on temporary memory storage.

Run the ordinary workflow or the installed HealthLinc workflow. In either
checkout order expect seven invitation emails plus one email per successful
visit link. Read each message twice. A
pre-commit interruption must leave the receiver empty. A lost response
after commit must leave one message. Reissue from Flutter search and
detail must produce distinct codes. Run `--delivery-timeout` separately
on a fresh bench and expect zero emails with working in-person recovery.

Run `--account-free` on a fresh site with this receiver. With patient
sign-in disabled and no patient account, check three visit emails and two
simulated payment texts. Frappe sends visit emails to the local inbox on
commit. Texts stay in the encrypted fixture inbox. No SMS provider is used.
Check the message counts against the issued actions and read each twice
before clearing its pending payload. Repeat the contact and expiration checks
on a fresh site with `--contact-window`.

Open the static link from each message in a new signed-out browser. It
targets the visit or payment entry link and carries no code or patient data.
Check that opening the link alone displays no visit details or balance.
Verify only the matching **Enter your code** link is visible and focused.
Press Tab, follow this link or tap the field. Verify focus before entry.
Enter the separate code, check the exact value in memory and stop on a
mismatch. Press Tab once from the field. The focused button must be
**See arrival instructions** for a visit or **View permitted amount** for
payment. Check both the accessible name and the visible focus indicator.
Submit with Enter or tap. Verify the original actor survives an assisted
retry and one simulated payment posts once.

Record the title and opening link announcements separately before any
keypress. On a delivered link, use Tab or Enter to reach the matching
field. Check the label and next action before typing on the desktop
keyboard. Press Tab once from the field and check the button name and
role. Retain silence on the first pass even if Shift+Tab and Tab work.
For a plain address or after switching tasks, navigate from practice
help with Tab. Repeat with staff still open in a separate context and
again in a fresh browser. Record visible focus and speech separately.

Inspect only aggregate counts. Never print messages or codes. Without the
local receiver the existing private inbox still supplies the test codes.

This exercises Frappe's message builder, post-commit callback and SMTP
client with a fixed synthetic destination. The local inbox still accepts
delivery in the issuing transaction. This test does not configure a
production sender or cover background retries, provider acceptance,
hosted mail delivery or deployment approval for Keycloak sign-in.

### Facility assignment during a signed-in session

Use the full installed Keycloak run with all five synthetic accounts. The
facility user initially has no assignment. The private control process
grants only the North ALF roster at practice A, then withdraws that grant
without ending the Keycloak session. Verify the following in the same tab.

- The initial landing returns HTTP 403.
- Reload after the grant returns HTTP 200 and a single synthetic alias.
  The other site, organization and practice stay out of the list.
  The other practice registrar still receives HTTP 403.
- Reload after withdrawal returns HTTP 403. No alias remains on that page.
  The registry journal has one prepared roster response for this viewer.

Only the test bench projects the fixture membership and four synthetic
service periods through the existing account and roster policies. The
aliases do not represent registry patients. This supplies no production
endpoint, enrollment decision, scheduling access or financial grant.
