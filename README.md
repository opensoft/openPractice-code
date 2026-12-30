# openPractice-code

## v0.3.0 portal source candidate

Use fictional data on loopback only. The [walkthrough](apps/rounds_lab/README.md)
combines login and family registration, clinic appointments, facility rounds and
staff planning. It keeps exercise state in memory. There is no live portal,
connector, clinical write or billing activation in this profile.

From this directory with Python 3.10 or later and the project test dependencies
installed, run the following command to exercise the eleven local case groups.

```sh
python3 -I -B scripts/verify_portal_release.py
```

The JSON on standard output counts successful test executions. Failures,
missing or empty test selections, skips and optimized Python stop the run.
Run the Chromium walkthrough separately as described in the linked guide. See
`spec/releases/v0.3.0.md` in the assembled source for the remaining gates.
These checks alone do not authorize deployment or publication.

## Repository layout

Releases are `vX.Y.Z[-rc.N]` tags on this repository. Each ships a
reproducible source archive of the whole Triad; see [RELEASING.md](RELEASING.md).

The **code leg** of the `openpractice` project: the implementation and its
tests. The requirements it implements live in
[`opensoft/openPractice-spec`](https://github.com/opensoft/openPractice-spec).

**Clone the assembly root, not this repository.** This leg is mounted as a
submodule at `code/` inside
[`opensoft/openPractice`](https://github.com/opensoft/openPractice), which
is what pins the commit of this repository that the project currently is:

```sh
git clone --recurse-submodules https://github.com/opensoft/openPractice.git
cd openPractice
make bootstrap
```

Working here directly is fine — it is an ordinary repository with an ordinary
branch. What advancing this leg does NOT do is advance the project: that is a
commit in the assembly root moving the gitlink, `contracts/code-pin.yaml` and
any workflow `@<sha>` reference together.

Being the code leg confers no authority over the implementation. The split is
navigation; authority travels in grants, and a project that keeps spec and
code in one repository is reviewed identically.

Topic: `xf-project-openpractice`.

## PracticeLab on Frappe

The authenticated Session Desk runs at `/practice` on a dedicated Frappe
v15 QA site. Enable it before installing the app.

```sh
bench --site practicelab.opensoft.dev set-config -p open_practice_practicelab 1
bench --site practicelab.opensoft.dev install-app open_practice
bench build --app open_practice
```

Installation seeds four synthetic patients and a demo clinic in the Frappe
site database. Add a Frappe Website User with the **OpenPractice Scheduler**
role for each tester. Site signup is disabled when the rehearsal is enabled.
Install and migration add the **openPractice** workspace and its **Session
Desk** shortcut on PracticeLab-enabled sites. Once Frappe site setup is
complete, Desk users with the **OpenPractice Scheduler** role can open the
shortcut from the sidebar. The scheduler records who booked the appointment
and who advanced each stage.
The host must serve Frappe with HTTPS and its normal session and CSRF handling.

In Session Desk, selecting **10-minute RN procedure** reserves one
procedure-qualified RN starting at the booked time. **Staffing demand** shows
the exact overlap intervals for the selected date, grouped by location.

For coverage comparison, set `open_practice_desk_openhr` in the Frappe site
configuration with `url`, a read-only `api_key` and `api_secret`, and
`series` mappings of Session Desk location reference to ISO date to openHR
roster series. Set `site_name` if the openHR endpoint requires it. Each roster
series must use the same location reference in its assignments. The desk
shows shortages separately for the published roster, the confirmed revisions
and approved attendance when that evidence is available.

Use the browser acceptance script in `deploy/practicelab/smoke.py` with
`PRACTICELAB_URL`, `PRACTICELAB_SMOKE_USER`, and
`PRACTICELAB_SMOKE_PASSWORD` in the process environment. Run it against a
fresh synthetic site. It signs in as the scheduler, books a visit, verifies
each transition through **Ready for billing**, and reads the saved state
after reloading the page.

### New Practice and openHR

On PracticeLab QA, start at `/start` and verify a work email. Set a password
and create one synthetic practice at `/new-practice`. The creator is the
practice owner and can invite a provider from **My Practices**. The provider
accepts through the email invitation and sees that same practice in **My Practices**.

Use a dedicated synthetic openHR site. Its `Company` DocType must have the
unique `custom_openpractice_request_id` Data field before enabling connection.
On that site, an operator can initialize the field once with
`env/bin/python -m open_practice.practicelab_onboarding_smoke install-request-field <openhr-site>`
from a bench where the `open_practice` Python package is available. Verify that
the target field has a database unique index. Give the PracticeLab service
identity read and create access to Company on that site. Set
`open_practice_openhr_url` to the target HTTPS origin and supply
`open_practice_openhr_token` from the deployment's secret store. Country and
currency default to United States and USD and can be set per site with
`open_practice_openhr_country` and `open_practice_openhr_currency`.

The PracticeLab GitHub test runs a separate openHR fork site and injects a lost
response after the target commits a synthetic creation. It reads Company back
over REST to confirm the link and deduplication. The fault proxy is specific to
the disposable acceptance environment.

For the hosted rehearsal, run the same browser script with
`PRACTICELAB_URL` pointing to the QA site and
`PRACTICELAB_OPENHR_TEST_URL` pointing directly to its native openHR target
for readback. Seed the dedicated synthetic users and group Company first.
Use an isolated QA fault proxy for the lost-response case, so it exercises
the same disconnect path without changing either production service.

## ClaimLab sandbox

Upload a synthetic 837P with `ISA15=T` to see simulated TA1, 999, and
277CA acknowledgments.

[Live 837P uploader](https://claimlab.opensoft.dev/) | [Live API examples](https://claimlab.opensoft.dev/#api) | [ClaimLab documentation](src/claimlab/README.md)

## Colorado Medicare Part B test workflow

Install `open_practice` on a disposable Frappe v15 site after setting its
`open_practice_novitas_test` site configuration value to `1`. Use synthetic
records for local tests and Novitas-approved test data for portal testing.

```sh
bench get-app --soft-link --skip-assets open_practice /path/to/this/checkout
bench --site test.localhost set-config --parse open_practice_novitas_test 1
bench --site test.localhost install-app open_practice
```

1. Set up **OpenPractice EDI Settings** as a System Manager. Use the enrolled
   JH submitter ID and provider identifiers. Set the first unused interchange
   control number for the disposable site. If the submitter reserves a
   numbered range for this test, enter its inclusive last number too. Each
   released batch uses the next available number in that range. Keep portal
   sign-in credentials in Novitasphere.
2. Assign **OpenPractice Test Biller** to the biller. Start an **OpenPractice
   Billing Case** using a chart encounter reference from
   `OC-MOCK-000001` through `OC-MOCK-000025`. The mock openChart adapter reads
   the version 1.0 clinical-facts billing subset and resolves the linked
   subscriber against the site's synthetic administrative roster. Confirm
   test primary Medicare Part B coverage and add the confirmed service charges.
   Submit the billing case to approve it for release.
3. Add approved billing cases to an **OpenPractice Claim Batch** and submit it.
   Release freezes the redacted billing data and the restricted PHI elements
   separately, with an opaque reference between them. A biller with
   **OpenPractice Billing Evidence** can choose **Download test 837P**.
   The download reconstructs the file from the frozen pair, verifies its
   recorded SHA-256 digest, and records an audit event. Each file uses
   Colorado Part B receiver and payer ID `04112` and test flag `T`. Follow the
   enrollment instructions for the size and composition of the test batch.
4. Use the enrolled test account to upload the file in **Novitasphere →
   Claim Submission/ERA**. A biller with **OpenPractice Billing Evidence**
   saves the portal transmission reference on the released batch and uses
   **Import Novitas acknowledgment** to import the original **999** first
   and then the original **277CA**. The import checks each report against the
   frozen export, retains its original bytes in restricted evidence, and
   records both digests with the transmission reference. A 999 can advance
   to the 277CA stage when its file result is accepted. The batch shows
   `Accepted` once every submitted claim has a matching acceptance in the
   277CA. This is a front-end claim acknowledgment.

   Any rejection marks the batch **Rejected**. Open **277CA claim results**
   on the saved batch to see which cases passed and which need review.
   A transaction or provider rejection is shown at its own level. Opening
   a result sends nothing and records no payment. A biller needs both test
   billing and evidence access, including access to the frozen offices.
   Each read verifies the frozen file, upload reference, 999 and 277CA.
   The original reports stay restricted.
   Desk checks every frozen office before listing or opening a registry
   submission. With both roles, a biller can follow a released case link
   after the original roster is removed. The visit must still match the
   approved patient binding and the biller must retain office access.
   Preparing or releasing another registry case requires a current mapping.

   The view matches each claim trace to the original billing case. An
   accepted case shows its [payer claim number](https://x12.org/resources/requests-for-interpretation/rfi-1808-835-and-277ca-tracking)
   from a single 2200D `REF*1K` with one to 50 letters or digits. Missing,
   ambiguous or unsupported numbers display as **Unavailable**. Never substitute the
   transmission reference or case name.

   If Novitas returns a TA1 interchange rejection, import the original TA1
   with the same action. Desk records the rejection code against the frozen
   export and shows **Not generated** for the 999 and 277CA. [Novitas TA1
   guide](https://www.novitas-solutions.com/webcenter/content/conn/UCM_Repository/uuid/dDocName%3A00004762)

[Novitas JH 837P companion guide](https://www.novitas-solutions.com/webcenter/content/conn/UCM_Repository/uuid/dDocName%3A00198701) · [Novitasphere upload instructions](https://www.novitas-solutions.com/webcenter/portal/MedicareJL/pagebyid?contentId=00027493)

For a registry-linked PracticeLab flu test, book and wrap an in-person session for a patient
with an explicit synthetic subscriber link. Select **Prepare flu test claim** in the registry
session desk. The saved draft can be reopened from the same session. A biller reviews the
mock diagnosis and service line, verifies coverage, and selects the approved place of service
before submitting the case.

Wrap-up records the end of the administrative workflow. On both test desks, a biller
sees **Waiting on clinical documentation** if the linked mock chart is unsigned.
**Check documentation** reads the chart again. The server also checks the signature
when preparing charges, even if the desk previously showed a signed result.

On a disposable Novitas test site, set `open_practice_mock_unsigned_encounters` to a
list of synthetic encounter references to exercise the hold. Set
`open_practice_test_filing_deadlines` to a map from synthetic appointment IDs to
payer-supplied timestamps with seconds and a UTC offset, such as
`2026-12-03T15:00:00-07:00`. Use only synthetic identifiers. Missing or invalid
deadlines display as unavailable. The countdown never releases a hold or sets a
filing policy. Remove the fixture reference to simulate a newly signed chart.

#### Compare synthetic patients before linking

The isolated staff preview uses an in-process openChart double and a temporary
SQLite journal. It has no live registry route. Use synthetic fixtures only.
Staff choose an existing openChart ID or explicitly create a clinical patient.
For an existing record they compare name, date of birth and administrative sex,
then confirm. A matching name and date alone cannot create a link.

Use the same spec checkout and clinical schema as the signed-visit checks below.
Set `RATIFIED_PATIENT_LINK_SCHEMA` to the absolute path of the adjacent
`openpractice-ehr-patient-link-1.0.schema.json`. Both files are byte-identical
at `748903b` and `fb20b27`. With the registry QA dependencies, Chromium and the
pinned Flutter SDK installed, run from the repository root.

```sh
export PYTHONPATH="$PWD/src"
python -m unittest discover -s tests/registry -p test_ehr_link.py
(
  cd apps/registry_staff
  flutter test --no-pub test/ehr_link_test.dart
  flutter build web --release --no-pub --pwa-strategy=none --no-web-resources-cdn \
    --base-href /assets/open_practice/registry_staff/ \
    --target test/ehr_link_preview.dart --output build/ehr-link-preview
)
python tests/registry/browser_ehr_link.py
```

The browser intercepts every request. The synthetic registrar has both
`patient.read` and `patient.ehr.link`. Confirmation uses a five-minute ticket
bound to the actor, office, practice, EHR route and both displayed records.
A lost reply can be retried with the same valid ticket and unchanged records.
If the clinical side acted and the ticket expires or the records change, the
approval alone never enables billing. Reconciliation across that boundary and
the live integration still need acceptance.

#### Check identity reviews and revocations locally

Use the synthetic patient-link prerequisites above and run
`python -m unittest discover -s tests/registry -p test_ehr_review.py`.
The registrar needs a separate `patient.ehr.review` grant for local decisions.
The system that opens the conflict owns its resolution. A second patient
claiming the same EHR reference cannot be confirmed on either side. Either
system can revoke independently. The registry saves the decision, coded audit
event and queued notice in one transaction, then checks the link again on
delivery. An expired or misdirected decision cannot restore billing access.

Tests cover lost responses, temporary peer outages, an actual two-connection
SQLite race, and suspension when the peer holds a dispatched date-of-birth
change. The review tests supply dispatch metadata. The publication tests
below start with real registry projections and a synthetic peer.

#### Check demographic publication locally

With the same prerequisites, run these tests from the repository root.

```sh
python -m unittest discover -s tests/registry -p test_ehr_publication.py
(cd apps/registry_staff && flutter test --no-pub test/ehr_publication_test.dart)
```

The Chromium command above also exercises the patient record. At phone and
desktop widths, it checks that a held update, a rejection and a delivery that
ran out of retries are still visible after reload.

In the isolated EB-06 and EB-07 harness, a trusted registry edit advances the
patient version and queues an encrypted snapshot per active link in the same
transaction. The publisher requires a dated contact and privacy lookup.
Conflicting alternate destinations and unsupported address types create
staff work. A separate worker reads a bounded batch for one EHR, checks
the link again at dispatch and retries with the original message ID.
The synthetic policy allows three attempts with 30-second worker leases.
No delivery takes place during an edit.

SQLite supplies the journal and the browser intercepts the patient read.
The fixture key lasts for the trial, including database reopen. Durable key
custody, a Frappe adapter, scheduled date changes, a running worker and live
EHR acceptance remain open. There is no public method or live EHR credential
in this test.

#### Schedule registry changes on a native site

The native registry checks dated contacts, confidential communications and
administrative status once each practice day. Install or migrate the practice
site with its EHR exchange configured so the link index and cron hook are
present. Keep the existing site journal key stable and separate from the
transport and link keys. Set `registry_ehr_calendar_owners` in the site's
private configuration only for offices opting in. This synthetic example
assigns blocked work to an active human roster entry with patient read access.

```json
{
  "registry_ehr_calendar_owners": {
    "practice-example": {"office-example": "roster-example"}
  }
}
```

With the Frappe scheduler enabled, `open_practice.registry.ehr_calendar.publish_due`
runs every minute. Each pass indexes up to 64 legacy links and checks up to
64 due links in configured offices. A backlog can take several passes. The next
check follows local midnight, including daylight saving changes. The integration
queues a sealed snapshot only when a version needs publication. During identity
review it records the version locally. Missing or ambiguous destinations block
unsafe updates. A `baseline_unavailable` alert means prior comparison evidence
could not be verified. Restore the original evidence before retrying.

The scheduler only writes local work. The separately operated `SiteDelivery`
worker requires an admitted peer and an explicit retry policy. The native
synthetic site test exercises this path with a chart double. No live exchange
or credentials are required.

#### Resume demographic delivery after a review

Use the same synthetic setup and run
`python -m unittest discover -s tests/registry -p test_ehr_resumption.py`.
The EB-08 cases use the same registry journal as the publication tests.
An EHR reviewer compares a specific version. If another edit arrives before
confirmation, the reviewed version applies first. The registry queues its
current snapshot once if the applied version is missing or older. A changed
date of birth goes through review again. Revocation cancels queued updates.

After a rejected date of birth, staff can correct the date or explicitly
request another review of the displayed value. In the local trial, correction
uses `patient.update`. Reassertion also requires `patient.ehr.review`.
The registry checks both grants, the link, the review and the current patient
version. It reads the snapshot itself. The intercepted browser checks cancel,
a concurrent edit, reload and the new review at both widths.

This is an isolated contract rehearsal. The EHR comparison and receipt
handling use synthetic stores. The link-only test journal cannot resume a
registry hold. Use the publisher's review service for registry-backed links.

#### Review a proposed EHR correction locally

Use the synthetic patient-link setup above and run these commands.

```sh
python -m unittest discover -s tests/registry -p test_ehr_corrections.py
(cd apps/registry_staff && flutter test --no-pub test/ehr_corrections_test.dart)
```

For EB-09 the receiving registry acknowledges a proposed name or birth date
and assigns it to a registrar. The registrar needs both `patient.ehr.review`
and `patient.update`, and cannot review their own record. An identity hold
hides the values and blocks both decisions. The clock keeps running. The
fixture advances it by a day and runs the escalation worker explicitly so
the cover and controller can see the overdue work. A revoked or superseded
link closes pending requests locally without a resolution message.

The intercepted Chromium test compares the current and proposed values,
cancels a decision, rejects a stale comparison and verifies both approval and
a coded decline after reload. Approval updates the shared party, advances the
patient version and queues the update and resolution together. Only the
originating EHR receives the request ID. A decline leaves the patient unchanged.

The Chromium case uses an intercepted API. For the native site case, run
`tests/registry/site_ehr_link.py` on a disposable bench as described above.
Migrate the site with EHR exchange enabled to create the correction journal.
Set `registry_ehr_corrections` in site configuration, keyed by practice ID
and then office ID, with `owner`, `cover` and `controller` roster binding IDs
and a positive integer `due_seconds` (default 86400). Configure human staff
with read, update and EHR review grants for the office. Work keeps the
assignment and deadline captured at receipt. The minute job raises up to
100 due items per office per pass, including items awaiting identity review.

An integration supplies the admitted peer and access to
`registry.ehr_correction_site.receive`. Staff decide using a fresh comparison
from the patient record. Approval and coded decline both queue a sealed
resolution. The same integration runs `SiteDelivery.resolutions.drain(limit=...)`
separately from the demographic queue. Supply the office route, journal key,
follow-up roster, attempt limit and admitted peer with `access` and `accept`.
Only the worker sends a decision. Every attempt checks the link, subject and
signed decision again. A new hold pauses retries. Revocation suppresses
outstanding decisions. A crashed worker's lease expires after 30 seconds.
A retry reuses the saved envelope. An exhausted attempt becomes roster-owned
work. The integration reads open message IDs and their assigned roster IDs
with `SiteDelivery.resolutions.follow_up()`. A blocked record is deferred
for repair without rewriting its sealed evidence. A late authenticated `message.ack` can settle a dispatched decision via
`SiteDelivery.resolutions.acknowledge`. The synthetic site test exercises
these integration methods with a simulated peer. Native peer transport and a
browser against this site still need separate verification.

#### Check EHR version admission and rejection privacy

With both pinned 1.0 schemas configured, run
`python -m unittest discover -s tests/registry -p test_ehr_boundary.py`.
Use the patient-link setup above and the clinical-facts path below.

The isolated registry and clinical reader both require a matching contract,
version and schema digest for the authenticated peer. For a malformed
correction, a trusted link with usable identifiers gets a rejected
`correction.ack`. The acknowledgment uses the saved subject, the original
message and request references, and a coded reason. The diagnostic contains
only the message ID, link ID and reason. An invalid proposal creates no work
and is never saved. If the return route cannot be verified, there is no
acknowledgment. Transport timeouts remain retryable without exposing peer text.

The shared-site test denies access to Frappe database methods during synthetic
contract calls. This checks the local adapters. A real shared Frappe deployment
and the openChart peer still require separate verification.

#### Enter a manual charge in a synthetic test practice

Manual entry is disabled by default. Use a test site with
`open_practice_novitas_test` set to `1` and choose one explicit value for
`open_practice_manual_charge_entry`.

- `unlinked` uses a synthetic superbill with no EHR. Omit the mock clinical
  facts, inactive link and unsigned encounter settings.
- `linked` uses the signed-visit configuration below. Only a verified
  `billable_facts_supported: false` response on an active link qualifies.
  A timeout, a missing schema, a revoked link or an empty result cannot
  authorize manual entry. Known unsigned visits remain on hold.

On a standalone rehearsal site, sign in as a named **OpenPractice Test Biller**.
Create an **OpenPractice Billing Case** and select **Manual**. Use visit
`SB-0001` for the unlinked example or `OC-MOCK-FLU-000001` for the linked
example, subscriber `BILLING-TEST-000001` and date `2026-11-20`. On a configured
registry test site, open **Enter charges manually** from the wrapped in-person
session instead. It supplies the visit, subscriber and date and leaves the
diagnoses and lines blank.

For this synthetic fixture, confirm final signed documentation, enter `Z23`
and add one `G0008` line for $25.00 with one unit and diagnosis pointer `1`.
Use POS `60` for this rehearsal only. Verify test coverage, save the charge,
submit the case and release a test claim batch. No portal upload is involved.

The server records the biller, UTC entry time and reason on the manual charge.
Changing coverage alone preserves the coder. The restricted snapshot holds
the entry provenance and the redacted record holds its digest. An authorized
reviewer can reproduce the frozen bytes. Manual charges have no signed chart
revision to compare. The filing exception has its own synthetic rehearsal below.

Set `RATIFIED_CLINICAL_FACTS_SCHEMA` as described below. From the repository
root with `src` on `PYTHONPATH`, run the following checks.

```sh
python -m unittest discover -s tests/registry -p 'test_manual*.py'
python -m unittest discover -s tests/registry -p 'test_documentation.py'
node --test tests/registry/coverage_review.test.cjs
(cd apps/registry_staff && flutter test test/registration_test.dart)
```

#### Exercise clinical changes after billing

The isolated EB-15 test links a synthetic patient, reads a signed mock
openChart visit and uses the versioned Encounter, Condition and Procedure
references to follow a charge in either direction. A named reviewer can look
up one line's original references. The journal audits that lookup. A
withdrawal can find every affected charge without asking for another read.

A current, independently resolved billing grant for the historical link
permits a pointer-only withdrawal after revocation or supersession. The
receiver checks the issuer, practice, office, subject, operation and pinned
clinical-facts 1.0 digest before looking up an earlier result. A repeated
delivery returns its recorded outcome. An unknown withdrawal reason becomes
`withdrawn` before fingerprinting. Only the designated integration operator
can see the test installation's aggregate totals by UTC date.

The SQLite fixture puts an unfinished charge on hold and assigns the work
to a roster member. A submitted claim offers **Correct** for a versioned
correction or **Correct** and **Void** for a withdrawal. A staff choice
records a follow-up request. It does not send a replacement or void, change
the frozen claim, or replace its simulated upload and acknowledgment evidence.

Use the same absolute `RATIFIED_PATIENT_LINK_SCHEMA` and
`RATIFIED_CLINICAL_FACTS_SCHEMA` paths as the link and signed-visit checks.
From the code root with `src` on `PYTHONPATH`, run

```sh
python -m unittest discover -s tests/registry -p test_clinical_changes.py
python -m unittest discover -s tests/registry -p test_clinical_release.py
python -m unittest discover -s tests/registry -p test_claim_follow_up.py
node --test tests/registry/coverage_review.test.cjs
```

The second suite drives the Billing Case and Claim Batch controllers with
synthetic Frappe documents. A saved case binds the current link, signed
revision and charge lines to the journal. The batch checks every binding
under the same withdrawal lock as the receiver before freezing the pair.
The first download, repeat downloads before upload and the first recorded
portal reference all recheck the hold. A missing journal or incomplete line
history stops release. The manual and unlinked paths use their existing rules.

On a saved case, a biller with evidence access and an assigned registry
review can choose **Review clinical change**. A held case offers no action.
After a recorded transmission, the biller can request follow-up without
changing the file or either acknowledgment. The test revokes the chart link
and checks that reconstruction still works without another chart read.

For a recorded transmission, choose **Request correction** or **Request
void** on the Billing Case, as offered. Open **Claim follow-up** on the
original Claim Batch to see your assigned requests. Each row shows when
the biller acted, the EHR change and the diagnoses as submitted. Use
**Open billing case** and **Compare diagnoses** to check the latest signed
chart separately. An ended link allows historical review only.

The journal records the decision and separate claim work together. Retrying
the same request reuses that work. A conflicting choice is refused. The
controller checks the original case, encounter, snapshot, file digest and
transmission reference, and verifies any saved acknowledgment reports.
The queue contains no subscriber details or copies of clinical facts.

This is a review queue. The portal reference and file digest identify our
submission. Neither supplies a payer claim control number. The action
creates no replacement or void claim, makes no posting and sends nothing.
Historical submissions without the original journal evidence cannot
acquire a new request through this flow.

Only the isolated test harness sets `open_practice_mock_clinical_review`
and binds the request to a synthetic journal. It uses the rehearsal roster.
The SQLite journal and Frappe doubles do not prove atomic persistence across
a real site transaction. A downloaded file with uncertain transmission
status still needs a policy decision. Hosted delivery, site migration,
clinical-facts 2.0 adoption and payer acceptance remain pending.

#### Exercise identity review at the filing threshold

The EB-17 and EB-18 test starts with a synthetic visit held for identity review.
When the filing threshold arrives, a named staff member must attest that they
verified identity and that the visit documentation is final and signed. The
biller then enters the charges manually. The link remains under review. A
separate hold still blocks release.

The local staff inbox shows the tier 3 cancellation deadline. The scheduler
can freeze one test 837P only after the full cancellation window has elapsed,
while the filing deadline is still in the future. The temporary SQLite journal
keeps encrypted decisions, work versions and the restricted snapshot separate
from the redacted submission. An authorized reader can reconstruct the exact
bytes even if the live filing policy changes.

The fixture uses 14 calendar days in Denver, a 30-minute window and either
`photo_id` or `two_identifiers` as the verification basis. These are test
inputs. There is no agent opt-in, hosted inbox, worker or transmission in
this rehearsal. The 999 and 277CA responses are simulated.

Set `RATIFIED_PATIENT_LINK_SCHEMA` to the patient-link 1.0 schema and
`OPENPRACTICE_TEST_THREAD_SCHEMA` to the absolute path of
`openspec/changes/define-revenue-cycle-core/contracts/openpractice-thread-1.0.schema.json`
from the openPractice-spec draft at `1f9afb0fa6bdbf007f0c229294515012be8c52b5`.
The draft is a test input only. With `src` on `PYTHONPATH`, run

```sh
python -m unittest discover -s tests/registry -p test_filing_review.py
```

#### Exercise the signed-visit contract locally

The existing standalone fixtures work without an EHR. For the isolated EB-13
rehearsal, use the clinical-facts 1.0 schema from
`openPractice-spec/openspec/changes/define-mvp-practice-foundation/contracts/`
at `fb20b27`. Set `RATIFIED_CLINICAL_FACTS_SCHEMA` to the absolute path of
`openpractice-ehr-clinical-facts-1.0.schema.json`. With the test dependencies
installed and `src` on `PYTHONPATH`, run the following from the code checkout.

```sh
python -m unittest open_practice.tests.test_clinical_handoff
python -m unittest discover -s tests/registry -p test_documentation.py
```

For a disposable Novitas test site with the schema mounted read-only and the
test dependencies available, set the following in the site configuration.

```json
{
  "open_practice_mock_clinical_facts": {
    "schema_path": "/fixtures/openpractice-ehr-clinical-facts-1.0.schema.json",
    "billable_facts_supported": false
  }
}
```

With `false` and manual entry disabled, the desk reports that the linked chart
cannot supply billing details.
No chart read or automatic charge follows. Set the flag to `true` only to exercise
the simulated signed-visit path. The mock supplies the billing session, capability,
a single Encounter pointer and fresh facts. The flu fixture supplies one synthetic
G0008 procedure and Z23. Switching between a static diagnosis-only fixture and a
procedure-bearing response requires reviewing the draft again. Frozen claims retain
their original bytes. To simulate a revoked link, put its synthetic link ID in
`open_practice_mock_inactive_links`. Invalid configuration, missing schema bytes
or a different digest stop the configured exchange. This test uses a mock peer and local billing session.

The charting system owns the visit, clinical intake and signed diagnosis.
openChart is the preferred integration and the example in this test slice.
Other charting systems can supply billing facts through an adapter. The
billing case stores a chart reference, a billing subscriber reference, a
service date, confirmed diagnosis count, and a revision digest. The release
keeps patient-linked identifiers, dates and codes in the restricted snapshot.
The frozen format preserves element order, separators and encoding so exporter
changes affect future releases while the existing file stays reproducible.

### Start a rehearsal from the Session Desk

On a PracticeLab site with the Novitas test flag enabled and the roster mode
set to rehearsal, a Desk user with both the **OpenPractice Scheduler** and
**OpenPractice Test Biller** roles can choose **Open test billing case** on a
wrapped in-person appointment for a demo patient at Demo clinic. The draft
uses that appointment's date and a mock openChart office encounter. Review the
case, verify synthetic coverage, and release it through the normal claim batch.

### Meds Rx flu administration rehearsal

Use `OC-MOCK-FLU-000001` through `OC-MOCK-FLU-000025` for synthetic flu-shot
visits. The mock chart supplies a finalized `Z23` diagnosis. Add one `G0008`
administration line with one unit and diagnosis pointer `1`. Use a demo charge
for local testing. This scenario assumes another entity supplied the vaccine.

Select `01` for the pharmacy POS rehearsal or `60` for the mass immunization
POS rehearsal. The selected code is written to `CLM05-1`. Use the POS, billing
route and rendering provider requirements confirmed for Meds Rx before any
Novitas submission. Rehearsal files use demonstration enrollment values and
synthetic subscribers. [CMS preventive vaccine billing guidance](https://www.cms.gov/regulations-and-guidance/guidance/manuals/downloads/clm104c18.pdf)

For a clinic at an assisted living facility, enter the facility name and
physical address in the billing case's **Service facility** section. Include
city, state and ZIP+4, with a second address line as needed. Enter the facility's
NPI if the test route calls for it. The 837P writes those values to Loop 2310C
and keeps the Meds Rx billing address in Loop 2010AA. [Novitas JH 837P companion guide](https://www.novitas-solutions.com/webcenter/content/conn/UCM_Repository/uuid/dDocName%3A00198701)

### Synthetic subscribers for the portal test

Ask the enrolled submitter to contact the [Novitas JH EDI Help Desk](https://www.novitas-solutions.com/webcenter/portal/MedicareJH/pagebyid?contentId=00004399)
for the Colorado Part B (`04112`) Novitasphere 837P test. Request assigned
synthetic subscribers or written approval to use an operator-supplied synthetic
roster. Ask which subscriber demographics, dates of service and service mix to
use, and whether the route supports both the 999 and 277CA for those cases.
Keep the EDI case or approval reference. Use only synthetic data confirmed for
the route. A valid MBI format alone cannot establish approval.

Configure a fresh disposable Frappe site before approving any cases. Install
the approved UTF-8 `subscriber-roster.csv` as
`sites/<site>/private/openpractice-novitas-synthetic-roster.csv`, readable by
the Frappe service user. The CSV has these columns.

```text
subscriber_ref,patient_first_name,patient_last_name,date_of_birth,administrative_sex,address,city,state,postal_code,member_id
```

Map the approved test subscribers to the mock links `BILLING-TEST-000001`
through `BILLING-TEST-000025` for the cases you plan to approve. Use ISO dates,
the authorized test demographics and the assigned or approved synthetic MBIs
without hyphens. Use the associated `OC-MOCK-…` encounter references to obtain
the synthetic dates and diagnoses. If the approved test instructions require
different dates, diagnoses or services, align the fixture and billing lines
with those instructions before releasing the batch.

```sh
bench --site test.localhost set-config -p open_practice_novitas_roster_approval \
  '{"reference":"YOUR-EDI-CASE-REFERENCE","sha256":"APPROVED-CSV-SHA256"}'
bench --site test.localhost set-config open_practice_novitas_roster_mode approved-synthetic
```

Use the lowercase SHA-256 of the exact CSV authorized under the payer
reference. Record the reference and digest together. If a site has an older
reference-only setting, confirm the approved CSV before updating the setting
for new work.

The default `rehearsal` mode uses the built-in `SYNTH…` member IDs for local
tests. In `approved-synthetic` mode, the CSV must match the digest in the
payer approval before staff can approve a case or release a batch. Release
also checks the digest recorded on each approved case. When the payer approves
a replacement roster, staff approve the affected cases against its new digest.
The frozen batch records the approval reference and digest. Reconstruction
reads the frozen records even if the live roster is later removed or replaced.

### Registry coverage for a synthetic claim

On a registry-linked test site, set `open_practice_novitas_payer_party` to the
registry organization ID for the approved test payer in that practice. Apply
the DocType migration before testing this workflow. The site must already
have an approved synthetic roster and a scoped subscriber-to-patient mapping.
Do not put a member number in the payer setting.

For each service date the biller verifies the patient's primary coverage.
The payer, self-subscriber and member ID must match. An inactive, missing or
ambiguous primary stops approval. A legacy test fixture can use the roster
alone only when it has no registry coverage history and no payer configured.

If coverage changes before release, open the submitted Billing Case and
select **Review coverage**. Check the registry for that service date before
confirming. A corrected member ID also requires a newly approved roster.
The confirmation names both changes when the roster has changed. A different
patient binding, a stale review or a case that already belongs to a released
batch cannot be reapproved.

The restricted snapshot keeps the version used for each claim. The redacted
record stores a digest of those references. The outbound file still uses
the approved roster. Corrections leave released claims and their original
coverage references intact.

To compare field mappings, export the same test cases from PC-ACE and compare the
two files with `python -m src.claimlab.x837p diff pcace.dat openpractice.837`.
Expect different transmission dates, times and control numbers between runs.

Run the Frappe lifecycle test on the disposable site.

```sh
bench --site test.localhost set-config --parse allow_tests 1
bench --site test.localhost run-tests --doctype 'OpenPractice Claim Batch'
```
## Two-phase MVP

**Phase 1** is a local, single-operator rehearsal. Enter a synthetic patient's
first and last name, with date of birth and a chart reference when useful, or
pick a saved patient. Book an in-person or telemedicine visit at an office or
clinic, a facility, or a patient's home. For a group visit, add patients to one
appointment and expand its roster to view patient details and enter primary
insurance. The schedule uses the group label and tracks session progress for
the whole group. One screen records arrival or session availability, patient
readiness, session start, session end and wrap-up. Session end signals the
room or call can be released and administrative handoff can begin. Wrap-up
requires explicit confirmation that the clinician finished charting and marks
the session ready for billing. The chart stays in the charting system.

The schedule uses Mountain Time. The session desk stores bookings, progress
timestamps and facility records in a local SQLite file. Install the app to get
its time zone data on Windows, then start the desk from this worktree.

```powershell
python -m pip install -e .
$env:PYTHONPATH = Join-Path (Get-Location) 'src'
python -m open_practice.session_desk --database (Join-Path $env:LOCALAPPDATA 'openPractice\session-desk.sqlite3')
```

Open `http://127.0.0.1:17824/` on the same machine. When booking, select a location
type, then choose a saved location or add one. Adding an office or facility
opens **Facilities**. Entering the 10-digit NPI looks up an organization in
the CMS NPI Registry and suggests its name, primary practice address, and
facility type when the registry has a recognized classification. Review or
edit the details before saving. Saving returns to the appointment with the
new facility selected. For a patient's home, record the address and living
arrangement in the appointment form. Saved homes appear for their associated
patient.

Open **Facilities** to search by name, NPI or address and filter by type or
status. Select a facility to view its information, edit it, or archive it.
Archived facilities stay in appointment history and can be restored from the
directory.

**Phase 2** adds the live chart completion and billing handoff, shared access
for staff, and the agreed administrative and clinical boundaries for telemedicine
preparation. The existing Colorado claim and staffing drafts can attach after
the basic appointment-to-wrap-up workflow is validated.

## openHR scheduling adapter

`OpenHRAdapter` uses Frappe REST to submit coverage requests and feed the
existing AP-11 variance engine. It reads three DocTypes from the HR site.

| DocType | Records used by openPractice |
| --- | --- |
| OpenPractice Roster Revision | Each submitted document is a full snapshot of one roster series, sequenced from 1. Sequence 1 is the frozen published roster. Later submissions are the revised roster. |
| OpenPractice Coverage Request | One request keyed by a random correlation ID. The payload contains only the location, role, qualification, exact time window and headcount. Reposting with the same ID and requirements is safe. |
| OpenPractice Attendance Reconciliation | Submitted reconciliations are sequenced from 1 for each roster revision. The latest reconciliation for the current revision supplies approved intervals and outstanding exception references. |

Roster and attendance interval rows carry `staff_id`, `location`, `role`,
`qualification`, `starts_at` and `ends_at`. Timestamps include the time
zone. In a submitted newer roster, set `coverage_request` on each assignment
that fills an open request. Preserve those links in later snapshots while the
assignments remain effective. Coverage stays pending until the linked assignments
in the current revised roster cover the requested role, qualification, headcount
and exact interval. Draft roster and attendance records are ignored.

### Run the provider conformance suite

From the assembly checkout in PowerShell, use both the code and spec legs for
this change. The suite reads the canonical schema from `CONTRACTS_DIR`.

```powershell
$env:CONTRACTS_DIR = Join-Path (Get-Location) 'spec/contracts'
$env:PYTHONPATH = Join-Path (Get-Location) 'code/src'
python -m pip install -r code/requirements-test.txt
python -m unittest discover -s code/src/open_practice/tests -v
```

This runs the canonical fixtures, AP-10 and AP-11 tests, and the loopback
openHR workflow. The adapter conformance assertions also run in both live
openHR cases when the corresponding test environment is configured.

Every code pull request runs the same Python suite and the disposable
PracticeLab browser tests in [GitHub Actions](.github/workflows/practicelab-smoke.yml).
The regression job reads the provider schema from the pinned spec revision.
Update that revision when the tests adopt a change to the provider contract.
Live T-26 and T-13 remain separate acceptance checks using the dedicated QA
openHR site and Teams Shifts accounts.

### Verify a hosted Staffing QA run after reload

Use PowerShell 7.2 or newer with Python, Playwright Chromium and an Azure CLI
session authorized to run commands on PracticeLab QA. Supply the running image
digest, the synthetic practice admin, the booking date and both eight-character
booking references displayed by Staffing QA. The two live checks must already
show Passed for that pair.

```powershell
python -m pip install playwright==1.65.2
python -m playwright install chromium
./deploy/practicelab/run_hosted_staffing_qa.ps1 -Image $imageDigest `
  -QaUser $syntheticAdmin -Practice $syntheticPractice -BookingDate $bookingDate `
  -FirstBooking $firstReference -SecondBooking $secondReference `
  -ReceiptPath $newReceiptPath
```

The runner reloads Staffing QA, checks the restored selections and saved T-26
and T-13 results, and writes a JSON receipt and screenshot. It revokes its
temporary session in Frappe and checks both the database and Redis. Each run
has an identifier that lets cleanup find the session even if the creation receipt
is lost. Azure confirmation can take up to four cleanup attempts. Treat the
verification as successful only when the runner exits successfully.

### Run T-26

The loopback rehearsal runs with the regular Python tests. It exercises the
adapter's HTTP requests and the existing demand and variance engines. To run
against a dedicated openHR test site, configure `OPENHR_T26_URL` and API key
and secret pairs for two test users:

- `OPENHR_T26_SERVICE_KEY` and `OPENHR_T26_SERVICE_SECRET` for a user with
  **OpenPractice Scheduling Integration**.
- `OPENHR_T26_MANAGER_KEY` and `OPENHR_T26_MANAGER_SECRET` for a different
  user with **HR Manager**.

If the test site needs the three DocTypes, run `scripts/setup_openhr_t26.py`
once with `OPENHR_T26_SETUP_KEY` and `OPENHR_T26_SETUP_SECRET` for a test-site
administrator. Assign the test users their roles after setup. The fixture
writes uniquely scoped synthetic roster, coverage and attendance records. It
submits the HR projections directly using the test manager's permissions.
The native-record acceptance case below exercises the automatic projection.

The live T-26 case is reported separately as
`test_t26_against_openhr_test_site` and is skipped when no URL is configured.

### Connect native openHR scheduling

Install the `integrations/openhr_ext` companion app in the openHR bench after
provisioning the three scheduling DocTypes. Copy the app directory to
`apps/openhr_ext`, install it in the bench Python environment with
`./env/bin/python -m pip install --no-deps -e apps/openhr_ext`, and add
`openhr_ext` to `sites/apps.txt`. Run `bench --site <site> install-app openhr_ext`.

In openHR, an HR Manager creates an **OpenPractice Native Roster** for one
location and work date. Its worker mapping is keyed by native Employee ID.
Each entry supplies the openPractice `staff_id`, `role` and `qualification`.
Link the native Shift Assignments to this roster and submit them, then submit
the roster to publish its frozen baseline. Submitting, changing or canceling a
linked assignment updates the revised roster. A replacement links to the
coverage request so the adapter can verify that it fills the requested shift.

Submitted native Attendance supplies approved in and out times. The companion
app matches the employee, shift type and date to the applicable assignment.
When more than one assignment matches, select it explicitly on Attendance.
The adapter reads any unresolved assignments alongside the approved intervals.

For native T-26, set the conformance environment above and use the dedicated test-site credentials, including
the setup account for creating synthetic employee and scheduling records. Set
`OPENHR_T26_NATIVE=1` and run the case below with IANA time-zone data available
to Python.

```powershell
python -m unittest -v open_practice.tests.test_openhr_native.OpenHRNativeSiteAcceptanceTest
```

## QuickBooks Time scheduling adapter

`QuickBooksTimeAdapter` uses the documented QuickBooks Time (TSheets) v1
API. It reads published shifts, scoped workers and qualifications, timed
approved leave, and timecard evidence through the shared 1.0 contract.
It posts an unassigned draft for a coverage request and waits for the
provider's published assignment. Intuit is moving the classic Time
experience into QuickBooks Online. Confirm that the tenant can use the
documented Time v1 endpoints before connecting it. [QuickBooks Time API
reference](https://tsheetsteam.github.io/api_docs/) · [Intuit migration
notice](https://quickbooks.intuit.com/learn-support/en-us/help-article/time-tracking/classic-quickbooks-time-moving-quickbooks-online/L5tnv0Sms_US_en_US)

Configure one calendar, workforce job-code mapping and account time zone per
roster series. Supply the account's authorized workforce mapping by QuickBooks
user ID. Each entry maps to one staff reference, role, qualification, skill
level and a credential expiry date or an explicitly nonexpiring credential.
A scheduled assignment counts only when the mapped worker's qualification
matches the job code and is valid through the end of the shift.

Pass an account-scoped bearer-token supplier to `QuickBooksTimeClient`.
The application owns OAuth authorization, token renewal and storage. The
Time v1 authorization is separate from the QuickBooks accounting connection.
The client sends the bearer token only to the documented API origin or to the
loopback fixture when explicitly configured. [Time v1 OAuth
documentation](https://tsheetsteam.github.io/api_docs/#authentication)

Keep one durable local SQLite history file per account, calendar and roster
series. Capture the published baseline with `get_staffing(series)` before
processing day-of changes. This freezes the first successful observation.
Later observations append revisions, and restarts read the same history.
A repeated request with the same correlation ID is idempotent. A retry
after an ambiguous create looks for the corresponding provider event and
keeps the request unresolved when the provider has yet to return it. Only a
published, qualified assignment counts as confirmation. [Schedule events
reference](https://tsheetsteam.github.io/api_docs/#schedule-events)

`get_workers(window)`, `get_leave(window)`, and `get_clock_events(window)`
return canonical messages. Date-only leave lacks an exact window and returns
an unavailable-feed error when it affects the requested dates. Clock events
reflect the boundaries of regular timecards. For approved attendance,
the adapter requires closed, timed entries within the worker's
`approved_to` date. Manual duration entries and unfinished or unapproved
timecards remain unresolved in the reconciliation. [Time off request
entries](https://tsheetsteam.github.io/api_docs/#time-off-request-entries) ·
[Timesheet approval fields](https://tsheetsteam.github.io/api_docs/#the-timesheet-object)

After setting up the shared conformance environment above, run the synthetic
QuickBooks Time acceptance suite from the assembly checkout.

```powershell
python -m unittest -v open_practice.tests.test_quickbooks_time_adapter
```

The tests use a loopback HTTP fixture with synthetic workforce records and
exercise the same conformance checks as the openHR T-26 tests.

### Run live T-12

The live case requires a dedicated Intuit test account with QuickBooks Time
v1 API access and approvals enabled. Its token must belong to a manager or
administrator who can manage schedules and timecards and approve time.
Use three existing synthetic staff with time tracking enabled and no
deliverable notification contacts. [Time v1 authorization](https://tsheetsteam.github.io/api_docs/#authentication) ·
[Time approval API](https://tsheetsteam.github.io/api_docs/#approving-time)

Set `OPENPRACTICE_T12_TIME_TOKEN` from the test account's secure token source.
Set `OPENPRACTICE_T12_CONFIG` to a JSON file with non-secret test settings.

- `account` is the test account's `client_url` from Time v1.
- `calendar_id` and `jobcode_id` select the synthetic schedule calendar and the active regular workforce job code.
- `user_ids` lists the original RN, callout RN, and float RN IDs in that order.
- `date` is a completed local test date with an empty 09:00–09:30 calendar window.
- `time_zone` is the account's IANA time zone.

The runner verifies the tenant and checks that approval will apply only to
timecards from this run. It posts and reads the draft through the adapter,
publishes the float in Time, records two synthetic timecards, and verifies
the approved attendance. The provider records remain available for inspection.

```powershell
python -m unittest -v open_practice.tests.test_quickbooks_time_live
```

## QuickBooks Online sandbox TimeActivity smoke test

This Windows QA runner uses the QuickBooks Online Accounting sandbox API to
create one synthetic, eight-minute, nonbillable employee TimeActivity and
read it back by ID. It uses the existing record on subsequent runs against
the same sandbox and state directory. Live QuickBooks Time v1 T-12 has its
own runner and tenant authorization.

Use a dedicated QA vault, a synthetic QuickBooks Online sandbox company, and
a signed-in Azure CLI identity with access to read secrets and update the
refresh grant. In the vault, store these JSON objects as secret values.

- `openpractice-qbo-sandbox-app` with string fields `client_id` and `client_secret`.
- `openpractice-qbo-sandbox-grant` with string fields `realm_id` and `refresh_token`.

From the code checkout, provide the Python used to run Azure CLI if it lives
in a separate environment. The runner needs IANA time-zone data when using a
non-UTC zone. Use a private state directory outside the checkout and reuse it
for every rerun so the runner can find the original receipt.

```powershell
$stateDir = Join-Path $env:LOCALAPPDATA 'openPractice/quickbooks-online-sandbox'
python scripts/qbo_sandbox/timeactivity_smoke.py `
  --vault-name '<qa-vault-name>' --subscription '<qa-subscription>' `
  --azure-cli-python '<path-to-python-with-azure-cli>' `
  --state-dir $stateDir --time-zone 'America/La_Paz'
```

The runner obtains an access token in memory and saves a replacement refresh
token to the vault when Intuit returns one. Keep its receipt and connection lock
in the state directory. The receipt carries the synthetic request and activity ID
so a retry can resume after an interrupted create or verify an existing record.

## Microsoft Teams Shifts adapter

Use TeamsShiftsClient with a Microsoft Graph bearer-token supplier and the
explicit team ID. Supply TeamsShiftsRoster with a series, site, scheduling
group ID, and finite window. Map Teams user IDs to openPractice staff IDs,
roles, and qualifications using TeamsShiftsWorker. Use a durable SQLite
history file for each roster scope. Capture the initial shared roster with
get_staffing(series) before changes to preserve the original assignments.

The adapter posts a draft open shift. The provider owns approval of the
claim, publication of the assignment, and confirmation of the timecard. The
adapter reads those changes and emits the existing staffing and clock
messages. Graph reads use Schedule.Read.All. Posting the draft requires
Schedule.ReadWrite.All. [Microsoft Graph Shifts API](https://learn.microsoft.com/en-us/graph/api/resources/shift?view=graph-rest-1.0)

Set the shared conformance environment as described above. Run the local
three-RN test and the additional Shifts checks with:

```powershell
python -m unittest -v open_practice.tests.test_teams_shifts_adapter
```

The fixture makes loopback HTTP requests with synthetic Microsoft Graph
responses.

### Synthetic staffing roster

Local QA uses stable identities: VA-01 through VA-02, LVN-01 through LVN-02,
RN-01 through RN-03, NP-01 through NP-02, and MD-01 through MD-02. To configure
a run, copy the [T-13 staffing fixture](src/open_practice/tests/fixtures/t13_staffing.json)
and edit each participating identity's specialty and assignment. The assignment
can be `scheduled` or `float`. Omit identities that aren't participating.
Load the file with `load_qa_run(path)`. Each run specifies one specialty per
participant, which the adapter uses as the qualification for matching coverage.

T-13 uses the three existing Teams QA accounts. RN-01 is the other scheduled RN,
RN-02 starts on the published roster and later approves the replacement as QA
manager, and RN-03 is the float. The fixture supplies the role and qualification
mapping for both the local rehearsal and the live QA run.

## Gusto approved attendance adapter

Create a `GustoTimeClient` for one Gusto company UUID. Its token supplier
receives that UUID and returns the company's OAuth access token with
`time_sheet:read`. The client defaults to the Gusto demo API. Use a separate
company grant for each employer. [Gusto strict access](https://docs.gusto.com/app-integrations/docs/strict-access)

Configure `GustoAttendanceAdapter` with the site, roster series, reporting
window, and company employee UUIDs mapped to `GustoWorker` records. The
worker's configured Gusto job UUID must identify work at the selected site.
Use the scheduler's published and revised evidence as input to
`adapter.reconcile(series, evidence)`. This returns the same planning
evidence with attendance from approved, site-mapped Gusto timesheets.
Classified totals that leave the placement of breaks or work unclear
appear as unresolved exceptions. [Gusto timesheet API](https://docs.gusto.com/app-integrations/reference/get-companies-company_uuid-time_tracking-time_sheets)

With the shared provider conformance environment configured, run:

```powershell
python -m unittest -v open_practice.tests.test_gusto_adapter
```

The loopback fixture reuses RN-01 through RN-03. It supplies the published
roster and float confirmation from a synthetic scheduler and the approvals
from synthetic Gusto HTTP responses. Gusto demo validation remains pending.

## OrangeHRM Starter clock evidence adapter

Configure `OrangeHRMAttendanceAdapter` with an HTTPS installation base URL
such as `https://hr.example.org/web/index.php`, a stable `source_id`, the
site `location`, and a `workers` mapping from OrangeHRM employee numbers
to openPractice staff IDs. Provide `site_for_punch(employee, record_id,
direction, instant)` to resolve each punch's site from trusted evidence.
The callback receives the instant in UTC and returns a site ID or `None`
when it cannot establish the site. Only punches confirmed for the requested
site enter the feed. A site-restricted clock source can establish the site
for all its punches. An employee's home site or planned assignment alone
cannot establish where a punch occurred. Supply a callable that
returns the current OAuth access token for a user allowed to read those
employees' attendance. Starter uses an authorization-code grant and
refresh tokens.
[OrangeHRM OAuth implementation](https://github.com/orangehrm/orangehrm/blob/v5.9.1/src/plugins/orangehrmCoreOAuthPlugin/Server/OAuthServer.php#L81-L86)

`get_clock_events(window)` reads the per-employee attendance API and returns
the canonical raw `clock_events` message. The source filters by local
punch-in date. Set `punch_in_history_start` to the earliest retained
punch-in date that could contribute an event, including open and overnight
records. The adapter reads that history through the requested end date and
filters the events to the exact window in UTC. Each employee's records
must fit in one complete response with at most 10,000 records and 8 MiB.
The adapter reports an unavailable feed on truncation and does not read
subsequent offset pages. The configured timeout bounds the entire feed
read. Starter reports punches to the minute. A separate provider supplies
roster publication and approved worked intervals.
[Employee attendance API](https://github.com/orangehrm/orangehrm/blob/v5.9.1/src/plugins/orangehrmAttendancePlugin/Api/EmployeeAttendanceRecordAPI.php#L137-L206)

With the shared provider conformance environment configured, run:

```powershell
python -m unittest -v open_practice.tests.test_orangehrm_adapter
```

The three-RN test uses a loopback OrangeHRM clock feed, a synthetic
scheduler, and separate synthetic manager approval. Live Starter
validation is pending.

## Horilla approved attendance adapter

Configure `HorillaAttendanceAdapter` with the installation URL, a callable
that returns a scoped JWT access token, the roster series and site, an
openPractice reporting window, and Horilla employee IDs mapped to
`HorillaWorker` records. Set `clock_zone` to the verified time zone of
the installation's stored attendance clock fields and
`attendance_history_start` to the earliest attendance date that could
contribute an interval. Include at least the calendar day before the
reporting window starts locally. Include earlier dates if older rows can
overlap the window.

Configure `approval_export_provider` to return the current JSON document
as a dictionary from storage controlled by authorized HR approvers. For a
read-only local mount, the callable can use
`json.loads(approval_path.read_text(encoding="utf-8"))` on the configured
path. The source publishes the complete active approval export and omits
revoked approvals. The attesting approver identifies actual worked
segments and their sites. Keep breaks outside those segments.

```json
{
  "contract": "openpractice-horilla-approvals/1.0",
  "installation": "https://horilla.example",
  "approvals": [
    {
      "attendance_id": 2,
      "employee_id": 103,
      "approved_by": "manager-test",
      "clock_in": "2026-11-26T09:12:00-07:00",
      "clock_out": "2026-11-26T09:20:00-07:00",
      "worked_segments": [
        {
          "location": "Denver",
          "starts_at": "2026-11-26T09:12:00-07:00",
          "ends_at": "2026-11-26T09:20:00-07:00"
        }
      ]
    }
  ]
}
```

Use the installation URL without a trailing slash and time-zone-aware
timestamps. The adapter matches the installation, employee, attendance
record, and exact closed clock span. Horilla's validation flag can be
set automatically. Attendance totals corroborate the approved segments
at whole-minute precision. Each segment keeps its exact timestamps and
only segments at the requested site contribute worked time.

Call `adapter.reconcile(series, scheduler_evidence)` to attach eligible
worked intervals to the scheduler's current roster. The caller provides
published and revised roster evidence. The `timeout` parameter bounds
the reconciliation, including both Horilla reads and both approval export
reads. Differences between observations make the feed unavailable.
[Validated attendance API](https://github.com/horilla/horilla-hr/blob/2.4.0/horilla_api/api_views/attendance/views.py#L260-L324) ·
[Clock-out validation](https://github.com/horilla/horilla-hr/blob/2.4.0/attendance/views/clock_in_out.py#L381-L393)

With the shared provider conformance environment configured, run
`python -m unittest -v open_practice.tests.test_horilla_adapter`.
The test uses Horilla-shaped loopback responses, a synthetic scheduler,
and synthetic evidence of approval for the same three RNs.

## ADP Workforce Now attendance adapter

Configure `ADPAttendanceAdapter` with a Workforce Now organization,
manager or supervisor associate ID, tenant team filter, OAuth bearer
token supplier, and a verifying mutual TLS context with the ADP-issued
client certificate and key loaded. The token connection needs the
`timeSheet.read` entitlement for Team Time Cards. The default gateway
is `https://api.adp.com`. Use `https://uat-api.adp.com` for an entitled
ADP test connection. [ADP authentication guide](https://developers.adp.com/guides/adp-marketplace-integration-guides/Making-Your-First-API-Call-With-POSTMAN) ·
[Team Time Cards guide](https://marketplace-cdn.adp.com/dev-portal/pdf/protected/Team_Time_Cards_API_Guide_for_ADP_Workforce_Now#page=5)

Bind the adapter to one roster series, site, reporting window and ADP pay
period start date, with the corresponding timecard time zone. Select a
period that includes the relevant time pairs, including any overnight work
that contributes to the reporting window. Map `(associateOID, positionID)`
to `ADPWorker` records and configure the tenant work pay codes and entry
labor allocation codes that identify each site. Include the allocation
codes of other sites that can occur in the feed so overlaps can be detected
across sites. Call `adapter.reconcile(series, scheduler_evidence)` using
published and revised roster evidence from the scheduler.

The adapter reads one complete Team Time Cards collection with expanded
day entries. It credits processed, manager-approved closed time pairs
through any stated approval cutoff. It leaves duration-only work, paired
entries with breaks or exceptions, and ambiguous site allocations
unresolved. The adapter treats an incomplete collection as unavailable.
The test exercises Workforce Now with a synthetic scheduler. Live
Workforce Now validation and RUN staffing API verification are pending.
[ADP Team Time Cards API contract](https://api-library-marketplace.adp.com/hcm-offrg-wfn/time/team-time-cards/v2/team-time-cards-swagger_v2-merged.json)

With the shared provider conformance environment configured, run
`python -m unittest -v open_practice.tests.test_adp_adapter`.

### BambooHR T-18

Configure `BambooHRAdapter` with a company HTTPS origin, an OAuth token
supplier, a `BambooHRRoster` for one schedule and site, BambooHR employee IDs
mapped to local staff roles and qualifications, and a durable SQLite history
file. Use the `scheduling:shifts` and `time_tracking:timesheets` read scopes.
Add `scheduling:shifts.write` to create an open shift. The tenant and OAuth
principal need access to Scheduling, Open Shifts and the configured
employees' timesheets.

Call `get_staffing(series)` to capture the published roster before tracking
day-of changes. `post_open_shift(request)` creates a claimable shift that
requires manager approval. The manager approves claims and timesheets in
BambooHR. Keep the same history file and coverage reference when repeating
a call after an uncertain response. The adapter looks for the existing
shift in the same schedule. Assignments count toward a request once both
the approved claim and eligible published assignment are visible. For
attendance, the clock entry must name the published shift it was worked
against.

With the provider conformance environment above, run
`python -m unittest -v open_practice.tests.test_bamboohr_adapter`.

### Odoo Community HR T-19

Configure `OdooAttendanceAdapter` with the HTTPS origin of a self-hosted
Odoo 19 Community instance, the database name, one company ID, a reporting
site and window, and a mapping from Odoo employee IDs to local staff roles
and qualifications. Supply an API key through `token_provider`. The key's
user must be able to read the mapped `hr.employee` and `hr.attendance`
records through JSON-2.

Pass scheduler-owned published and revised roster snapshots to
`reconcile(roster_series, evidence)`. The caller supplies a current HR
approval export through `approval_export_provider`. The export has fields
`contract` (`openpractice-odoo-approvals/1.0`), `origin`, `database`,
`company_id` and `approvals`. Each approval includes `attendance_id`,
`employee_id`, `write_date` as returned by Odoo, `clock_in`, `clock_out`,
`approved_by` and `worked_segments`. Each segment gives `location`,
`starts_at` and `ends_at`. Use offset-aware times for clock and segment
boundaries. The authorized HR source omits revoked approvals. An empty
`approvals` list means approvals are currently absent.

The adapter preserves the scheduler snapshots and requires approved
segments to match the source punches, record version and total worked
hours. With the conformance environment above, run
`python -m unittest -v open_practice.tests.test_odoo_adapter`.

### TimeTrex Community T-20

Configure `TimeTrexAdapter` with a TimeTrex HTTPS JSON endpoint ending in
`/api/json/api.php`, a scoped API session supplier, one company and pay
period, the reporting window, and employee and branch mappings. Set the
API user's date format to `Y-m-d`, time format to `G:i:s T`, and time zone
to UTC. The API account needs read access to the mapped employees, their
schedules, punches, worked totals, and timesheet verifications and
authorizations.

Use `read_scheduled_assignments()` to read Working slots for the site.
Pass the scheduler's published roster, confirmed revisions, and coverage
links to `reconcile(roster_series, evidence)`. The adapter joins closed
punch pairs with exact Worked rows and the matching supervisor-authorized
timesheet. Use a reporting window within the selected pay period and a
workforce small enough for each scoped read to fit on one page.

With the provider conformance environment above, run
`python -m unittest -v open_practice.tests.test_timetrex_adapter`.
