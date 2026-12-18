# Patient Registry standalone development

The `002-patient-registry` worktree starts at code `99f4f614d6283db9c4bc9d7ccd6e2a9f2dfb1a8b`. That reviewed main revision contains the staffing and adapter modules. Feature 1 adds the minimal standalone Frappe package and uses synthetic practice and roster inputs. The alpha.1 rollout and its app remain the signup and onboarding session's responsibility. The alpha.2 upgrade will use their exact qualified base. [Feature 1 handoff](https://github.com/opensoft/openPractice-spec/tree/60ad5e65e4e87a5a3e1ae8c5f2dd4fcde4b44c0d/specs/002-patient-registry) · [Approved foundation](https://github.com/opensoft/openPractice-spec/blob/5e34a07951bbcebd0215270967160028fde746b3/openspec/changes/define-mvp-practice-foundation/owner-ratification.md)

## Portable unit checks

From the code leg on Windows:

```powershell
$env:PYTHONPATH = Join-Path (Get-Location) 'src'
py -3.12 -B -m unittest discover -s tests/registry -v
```

The test-first increment covers Frappe package metadata and the internal named staff grant policy. An authenticated identity and current role grant must match the requested practice, office and capability. Unverified states and reserved or ungranted identities are denied. The caller resolves the session, grant, required capability and scope from server state. The unit tests run without network services and do not require patient data.

## Pinned bench and staff browser

The disposable Linux bench uses [runtime-lock.yml](runtime-lock.yml) and installs Frappe and openPractice. Run `bash deploy/registry/run-bench-tests.sh` for the standalone install, migration and API checks.

The runner validates the [synthetic fixture manifest](../../tests/registry/fixtures/standalone.json) before building the bench. The seed and acceptance tests use its two practice scopes, named registrar accounts, dates, audit values and local dependency fixtures. Run `python3 -B tests/registry/bench_acceptance.py lint-fixtures` to validate the same manifest without starting containers. The disposable runner generates its own credentials.

The MariaDB container requires InnoDB table encryption and enables encryption for the redo log, disk-backed temporary data and any binary logs. A network-isolated initializer generates a random 256-bit key in a separate per-run Docker volume. MariaDB mounts it read-only, under the database service account. The application container has no key mount. The runner checks that an unprivileged user cannot read the key and removes the volume during cleanup. After migration, Frappe's site-level command converts any non-InnoDB base tables. The runner then requires every site table to use InnoDB and every site entry in the InnoDB dictionary to have an active encryption scheme and key version. Hosted key custody and storage qualification use the hosted environment's own configuration. [MariaDB InnoDB encryption](https://mariadb.com/docs/server/security/encryption/data-at-rest-encryption/innodb-encryption/innodb-enabling-encryption)

The disposable site's native Frappe System Settings use the 15-minute idle window pinned in `runtime-lock.yml`. The acceptance test temporarily shortens that window, opens named staff sessions and lets two idle naturally. A session with recent activity stays authorized. Both expired sessions are denied at the registry API, and the verified audit sequence and patient revision stay unchanged. The runner restores the pinned window before staff browser tests. Hosted sites set their idle policy through their own Frappe System Settings. [Frappe System Settings](https://docs.frappe.io/erpnext/system-settings#sessions-login-methods-and-brute-force-protection)

To include the staff workspace, check out the Flutter version and commit from the lock, then run `bash deploy/registry/build-staff-web.sh /path/to/flutter`. This builds the application into the app's public assets. Follow the registry CI workflow to install the pinned Playwright dependencies and set `REGISTRY_BROWSER_PYTHON` before running the bench. The browser enters through PracticeLab Home and uses the existing named Frappe session and CSRF token. Registry requests use same-origin POST bodies and `Cache-Control: no-store`. The workspace holds patient data in memory and starts without a selected patient after reload.

The registry browser rehearsal builds the PracticeLab image with `INCLUDE_REGISTRY_STAFF=1`. To build that image after compiling the staff app, run `docker build --platform linux/amd64 -f deploy/practicelab/Dockerfile --build-arg INCLUDE_REGISTRY_STAFF=1 -t openpractice-registry:local .` from the repository root. The build checks the compiled entry files and installs the pinned audit dependency. The browser rehearsal runs that image against the disposable database and records the local image ID. Hosted acceptance records the registry digest of the approved image that actually ran.

The runner uses a digest-pinned reverse proxy on the same disposable network as Frappe. The browser entry publishes only the proxy, on host loopback. A per-run CA issues the loopback certificate. The runner removes the CA private key after issuance and supplies the public CA to Python, Playwright and Chromium. Chromium uses a temporary NSS database when there is no legacy database. With a legacy database, the runner imports the uniquely named CA and removes it during cleanup. Browser runs require `certutil` from `libnss3-tools`. The HTTP client checks TLS 1.2 and 1.3 and refusal of TLS 1.1, an unknown CA and a mismatched name. Both clients check the named session cookie's `Secure` and `HttpOnly` flags. [Chromium certificate management](https://chromium.googlesource.com/chromium/src.git/%2B/master/docs/linux/cert_management.md)

Hosted signup-to-registry upgrade acceptance requires the qualified alpha.1 setup and a separately granted synthetic registrar.

The registry CI source-to-candidate rehearsal builds the pinned PracticeLab source revision and the registry candidate as separate images. The source container completes synthetic signup and setup on a disposable site. The candidate container mounts the same sites volume, migrates and replays the migration, then tests the explicitly granted registrar, setup-only denial and second-practice denial. The job records both image IDs. For a candidate branch outside the regular upgrade runs, dispatch the **Registry pinned Frappe acceptance** workflow with `registry_upgrade` enabled. Hosted T049 records the approved source and target registry digests on the dedicated site.

### Registry staffing and openHR

Staff with `session.schedule` can choose **Staffing demand** for an office date. The report uses the saved procedure windows in Mountain Time. It makes no provider request on initial load or **Refresh demand**.

**Check openHR coverage** reads one location and date. The site operator can opt in with the server-side `open_practice_registry_openhr` configuration. Key each entry by the registry practice ID. Set the following fields on that entry.

| Key | Value |
| --- | --- |
| `company` | The exact openHR Company on the connected Practice Setup |
| `url` and optional `site_name` | The openHR origin and optional Frappe site name used for this setup |
| `api_key` and `api_secret` | Inject from site secrets for a read-only openHR account restricted to this Company |
| `series` | Nested keys for registry office ID, location ID, then `YYYY-MM-DD`, with the openHR roster series as the value |

Use a dedicated series for each practice, office, location and day. The openHR assignments must use the corresponding registry location ID. The operator owns this mapping. The legacy Desk's site-wide location map does not apply. Changing the selected location or refreshing demand clears the previous comparison.

The display shows shortages against the published plan, latest confirmed plan and approved attendance. A requested replacement contributes no coverage until it appears on a submitted roster. Missing reconciliation leaves attendance pending. A missing mapping, changed Company, unavailable provider or mismatched assignment location leaves coverage unknown. Map every native work date that can cover the selected Mountain day. Include the previous date for overnight shifts and the following date when the provider clock crosses midnight earlier. Use a distinct series for each date. The check reads the selected date and any mapped adjacent dates. Every requested series must load. Overlapping assignments for the same worker leave coverage unknown. A procedure carried in from yesterday needs both series. The count of unresolved attendance exceptions covers entire contributing reports, including adjacent work dates. The provider supplies no times for individual exceptions. Demand remains available. Scheduling access shows a short reference, the booking date and the Mountain start time for each affected procedure. Staff with patient search access can match that reference to the selected patient’s Session Desk card. Scheduling alone does not open patient search. The date may be the day before an overnight gap. These short labels are for display only. The report omits raw appointment IDs, names, patient identifiers and staff identifiers. If labels collide, it shows only the count for that gap. Refreshing demand clears the comparison. The check does not post shifts or approve time.

### Staff release fixtures

The web build checks the Flutter output and the staged public folder for the three required entry files and known synthetic fixture markers. Run the same check on an existing build with `python3 -B deploy/registry/verify_image_source.py --staff-build src/open_practice/public/registry_staff`. Keep the isolated EHR preview in its own test output folder. A failed check leaves the files available for inspection. Rebuild in a clean output folder before packaging.

The upgrade verifier also checks each packaged staff asset for the same literal markers, including the preview's test-only API placeholder. This check detects accidental inclusion of known fixtures. The release owner still verifies the complete image digest and the data reviewer checks fixture provenance and artifacts.

### Check approved claims before an upgrade

On a site with the OpenPractice billing tables, check for approved G0008-only cases that have no released batch and lack a supported flu test place of service. Earlier versions could treat a signed encounter as an office visit and accept a blank value or 11. The test exporter now requires 01 or 60 for administration-only cases. Approval locks the field, so an affected case cannot be released after the upgrade.

Run this read-only query against the source site's MariaDB database with billing writes paused. Keep writes paused through cutover. Record only the count. The query deliberately includes possible matches with extra characters or whitespace so that legacy padded codes receive review. Compare the place of service byte for byte. MariaDB can treat trailing spaces and full-width digits as equivalent to the valid codes, but the exporter requires exactly 01 or 60.

```sql
SELECT COUNT(*) AS cases_to_review
FROM (
    SELECT c.name
    FROM `tabOpenPractice Billing Case` c
    JOIN `tabOpenPractice Billing Charge` l
      ON l.parent = c.name
     AND l.parenttype = 'OpenPractice Billing Case'
     AND l.parentfield = 'charges'
    WHERE c.docstatus = 1
      AND COALESCE(c.claim_batch, '') = ''
      AND HEX(COALESCE(c.place_of_service, '')) NOT IN (HEX('01'), HEX('60'))
    GROUP BY c.name
    HAVING SUM(CASE WHEN INSTR(UPPER(COALESCE(l.procedure_code, '')), 'G0008') > 0
                    THEN 1 ELSE 0 END) = COUNT(*)
) affected;
```

A zero count clears this compatibility check. If the count is positive, pause the upgrade and ask the billing owner to review the affected approvals under the practice's correction process. A failed query gives no clearance. Do not infer a place of service, edit submitted rows directly, or release a batch to clear the count. Recheck after resolution. Existing frozen submissions retain their original evidence.

### Qualify the published Frappe 16 candidate

A push to `review/t051-registry-d9c7902` starts **Registry Frappe 16 published
image acceptance** for independent review. Manual dispatch is available once
the workflow is registered on the default branch. Before pushing, restrict
the protected environment to the selected branch, prevent self-review and
administrator bypass, and set these environment variables from the reviewed
QA package record.

- `OPENPRACTICE_CI_COMMIT` holds the full approved code commit.
- `OPENPRACTICE_TARGET_DIGEST` holds the QA image digest.
- `OPENPRACTICE_APP_MANIFEST` holds the application file manifest hash.

Compare the head, workflow diff and package record before approval. A stale
commit or mismatched dispatch input fails before login. The job uses the
environment without creating a deployment. Its Linux runner preloads the
test images before launching the browser with only loopback networking.
The temporary TLS relay uses the Docker socket to reach the internal bench.
The upgrade fixture sets the pinned idle policy on the disposable source
site before signup. It checks the stored setting and the effective Frappe
timeout before upgrade, after the first migration, after replay and at
handoff. Target checks never reset the policy. The fixture also verifies
that saved appointment rows are unchanged before exercising retries.

For manual dispatch, select the reviewed candidate revision. Use the QA release record for both the image digest
(`sha256:` followed by 64 lowercase hex digits) and the SHA-256 of
`files.sha256` (64 lowercase hex digits). The manifest lists the exact Git
package files under `src/open_practice` and `src/claimlab`, `pyproject.toml`
and the generated staff site. The manifest excludes generated installation
metadata and the base image’s openHR integration. Each line contains a lowercase
SHA-256, two spaces, a relative POSIX path and a newline, sorted by path.

The workflow expects a protected `openpractice-registry-qa` environment with
an approved reviewer and a pull-only identity limited to the source and
candidate repositories. Supply `OPENPRACTICE_QA_PULL_USER` and
`OPENPRACTICE_QA_PULL_PASSWORD` as environment secrets. They are used only
for the private pulls. The workflow discards the temporary Docker login
before executing any fixture. It never pushes images or changes a site.

The Frappe 16 lock selects the published v0.1.1 upgrade source and exact
service images. The source revision and image digest together select its
Windows Git export format. All packaged files still undergo byte comparison.
The runner also checks an empty install, TLS to MariaDB, encrypted tables,
both upgraded and fresh site storage, migration replay, registrar isolation, the
historical 837P, simulated acknowledgments and HTTP acceptance. The hosted
job always includes the pinned staff browser. When a test switches
synthetic billing settings, the fixture waits out the 60-second Frappe
16.65.0 configuration cache in every worker before checking the response. Separate T049 restore,
T050 review and T051 promotion decisions still apply.

For a published pair already pulled by digest on an isolated Linux runner,
check out the approved candidate and run the same bench command.

```sh
REGISTRY_BROWSER_PYTHON="$playwright_python" \
  bash deploy/registry/run-bench-tests.sh --published-v16 "$target_digest" "$manifest_sha256"
```

For local development, preload the source and service images. Use this
command with an unpublished local target. It is refused in CI. The
candidate commit identifies the app files in the image. Tests, settings
and the browser client come from the runner checkout, which may differ.
The runner prints both revisions. Keep the exact test inputs with the
local result if the checkout includes changes. With no
browser environment variable the network stays internal and the run tests
the HTTP API without Chromium. This local result cannot establish hosted
qualification.

```sh
bash deploy/registry/run-bench-tests.sh --local-v16 "$local_image_id" "$manifest_sha256" "$candidate_commit"
```

### Rehearse one synthetic enrollment approval

Use the same local Frappe 16 runner and verified image inputs as above. Use
a disposable site and synthetic data only. Run the full registry suite
separately. CI refuses this focused mode.

```sh
bash deploy/registry/run-bench-tests.sh --local-participation-v16 "$local_image_id" "$manifest_sha256" "$candidate_commit"
```

The installed application supplies the planner, Claim Batch controller,
frozen records and acknowledgment processing. The fixture supplies mock
approvals and charges. No payer is contacted.

**Synthetic test sites only.** A registry booking needs one matching rule on
the service date. The test writes a site-private file named
`private/openpractice-novitas-synthetic-renderers.json`. Its JSON object has
`schema` set to `openpractice.synthetic-renderers.v2`, `synthetic` set to
`true`, and an array named `rules`. See `synthetic_renderer_rule` in
`tests/registry/bench_acceptance.py` for the complete synthetic example.
The site operator pins the file's exact SHA-256 as
`open_practice_novitas_renderers_sha256` in `site_config.json`. Keep both
outside the repository. A change to the file or a missing pin holds the batch
until the independent evidence and its pin agree.

The submission checks the saved clinician, office, location, practice, Part B
product, billing NPI and tax identity. The prepared rendering identity must
match the one decision covering the service date, inclusive of both bounds.
Ordinary submissions hold the entire batch on failure. Existing frozen records
remain readable under their original access rules. No current enrollment data
is needed to reproduce them.

The focused test first tries 24 direct submissions with invalid evidence.
It then exercises the queue planner separately. Of 25 visits at $25 each,
12 belong to another clinician, two fall outside the approved dates and one
fails the coverage check. The other ten must appear in one $250 file.
A retry must preserve its digest and 15 outstanding cases. Ordinary Desk
submission does not run the queue planner automatically.

Keep the files local. This fixture supplies no real enrollment authority.
The billing owner must still confirm the evidence source and mapping.

### Legacy Frappe 15 rehearsal with published images

Use a disposable Linux Docker runner with access to the approved registry. Take the source commit and both repository digest references from the release records. Check out the target source revision so the fixtures and runtime lock match the target image. Pull the images by digest before running the bench and use the pinned Playwright environment for staff browser acceptance.

```sh
docker pull --platform linux/amd64 "$source_image"
docker pull --platform linux/amd64 "$target_image"
REGISTRY_UPGRADE_FROM="$source_commit" \
  REGISTRY_UPGRADE_SOURCE_IMAGE="$source_image" \
  REGISTRY_UPGRADE_TARGET_IMAGE="$target_image" \
  REGISTRY_BROWSER_PYTHON="$playwright_python" \
  bash deploy/registry/run-bench-tests.sh
```

The published PracticeLab source at `606466c36947509fe1b96d357788ad969f83a2f3`
and `acropensoftxfactoryqa.azurecr.io/apps/open-practice@sha256:ee4794e9f7c5d0b643a678f1bc63aa19e08246b5ee4e68ca7f2a3e0dba87885c`
uses the Windows Git archive format. For this exact pair, the verifier sets
`core.autocrlf=true` and `core.eol=crlf` for the archive command only.
Outside these two pinned source pairs, all archives keep the
checkout's archive settings. File hashes always cover the original image
bytes. A single changed line ending still fails verification.

The runner checks both local repository digests and the locked platform before creating containers. It runs and records the corresponding image IDs. Before signup or migration, it compares the source image's tracked app files with `REGISTRY_UPGRADE_FROM` and the target image's tracked app files with the checkout's exact commit. This compares `pyproject.toml`, `src/open_practice`, and `src/claimlab`. The verifier rejects untracked package files and allows regular generated staff browser assets in their build directory. The image digests identify the complete images, including those generated assets. Omit `REGISTRY_UPGRADE_TARGET_IMAGE` to test a published source against a locally built candidate. A disposable run supplies artifact compatibility evidence for T045. T049 requires the approved hosted site's signup, setup, upgrade and access results.
