# Registry restore in quarantine

Run a restore rehearsal on an isolated site with ingress blocked, no queue workers, and no live integration credentials. Stop the restore site's web processes before importing data. Frappe 16 caches site configuration inside each web process, including a previous release decision. Set `registry_recovery_quarantine` to `1` before each import, including on a site that previously passed release. The openPractice request hook replies with HTTP 503 and the worker hook refuses jobs during quarantine. Keep scheduler, email, and outbound workers offline during recovery and verification.

## Checkpoint and backup

Treat the site configuration backup as sensitive even when its filename contains `-enc`. Frappe 16.65.0 applies native GPG encryption to the database and public and private file archives. Keep the site configuration separate from those archives and protect its secrets independently. Preserve the original field encryption key if the site has one. Verify that a restored encrypted value decrypts before reopening access.

Record the trusted sequence and digest for each practice from a healthy source. Keep the record and the independent audit journal outside the database backup. Store the original registry audit key and the database backup key separately in the site's approved secret store. A checkpoint taken from a restored copy cannot establish the current head.

For a mounted audit key, set `registry_audit_key_file` to the absolute path supplied by the site's approved secret store. Mount the original 32-byte key as one line of 64 hexadecimal characters. On Unix, use a private read mode such as `0400` or `0440` with an approved reader group. The configured file takes precedence over an existing inline `registry_audit_key`, and a missing or invalid file stops audit and token operations.

Check the runtime key source and private journal access from the site operator's Bench session. The command returns status only. Verify the journal's independent persistence through the approved storage configuration and recovery rehearsal.

```sh
bench --site "$source_site" execute open_practice.registry.audit.verify_audit_configuration
```

```sh
bench --site "$source_site" execute open_practice.registry.audit.verified_checkpoint \
  --kwargs '{"practice_id":"practice-reference"}'
```

Before taking a full native Frappe backup, check the source site's backup encryption setting and key. For new native backups, use a randomly generated 32-byte key encoded as 64 hexadecimal characters. Frappe v15 passes the key as a GnuPG command argument. The preflight rejects values the native command can misinterpret, including a leading dash. Keep the original key for any prior protected backups.

~~~sh
bench --site "$source_site" execute open_practice.registry.recovery.check_database_backup_settings
~~~

Run native backup in private staging storage. Before transferring the database dump, authenticate its output with the configured key. The Bench command returns verification status and discards decrypted bytes. Use only verified output for transfer or recovery. Keep the configuration backup in separately approved storage because it can contain credentials. The pinned rehearsal imports the encrypted database backup into a synthetic site and verifies that Frappe reseals it after import.

~~~sh
bench --site "$source_site" execute open_practice.registry.recovery.verify_database_backup_encryption \
  --kwargs '{"path":"/approved/private-staging/database-enc.sql.gz"}'
~~~

## Provision a registrar for a bound practice

Use offline Bench on the serving source after the practice approves the named registrar and primary office. Confirm the practice's approval through its operating procedure. Supply the opaque approval reference and the two distinct active human roster references in the bound practice. The site operator runs this command through the existing privileged shell. A practice setup login does not authorize provisioning.

For a practice without audit history, run `bench --site "$source_site" execute open_practice.registry.audit.initialize_practice_anchor --kwargs '{"practice_id":"practice-reference"}'` on the source before granting access. The provisioning command grants practice-wide patient search for duplicate checks and limits patient registration, reading, updates, deactivation and reactivation to the primary office. It commits the grant rows with one anchored operator event. The event binds the approval reference by keyed digest and records the approver, registrar and issued grant IDs. Retry with the same approval to recover the same receipt. A replay refuses a changed or revoked grant.

```sh
bench --site "$source_site" execute open_practice.registry.registrar_provisioning.provision_registrar \
  --kwargs '{"practice_id":"practice-reference","registrar_roster":"registrar-roster-reference","operator_roster":"approver-roster-reference","approval_ref":"approval-reference"}'
```

## Designate rendering clinicians for Registry bookings

After migration, verify the practice and clinician identities on the serving site before opening scheduling.
Every existing binding starts unmarked. A scheduling grant alone never makes someone a rendering clinician.
Use a named site operator distinct from the clinician, an approved reference unique to this decision,
and the exact active human roster IDs in the same bound practice. Run from the trusted bench shell.

```sh
bench --site SITE execute open_practice.registry.registrar_provisioning.set_rendering_clinician \
  --kwargs '{"practice_id":"PRACTICE","clinician_roster":"CLINICIAN","operator_roster":"OPERATOR","approval_ref":"APPROVAL","enabled":True}'
```

Retain the event ID. Repeating that approval with the same inputs returns the receipt while the state matches.
Check that the intended entry appears in **Rendering provider** for this practice only. With no eligible entry,
new bookings stay disabled. The designation grants no scheduling or patient access. To withdraw, repeat the command
with a new approval and `"enabled":False`. Use the Python literals `True` and `False` with Bench.
An authorized operator can also withdraw after the target account or binding is disabled.
Check that the entry disappears after refresh.
Existing sessions keep their recorded roster reference. Visits recorded without a provider stay unassigned.
Reconcile the approved roster after recovery before allowing new bookings.

## Staff patient links

Initial links are off by default. A clinician assignment, a matching name or
a patient read grant cannot activate a link. The server requires an active
patient and the same named staff member with both `patient.read` and
`patient.ehr.link` in that office. Only a current patient view offers the
action. Confirm a comparison explicitly. After an interrupted request use
the latest request check before trying again.

Before enabling an office, obtain bilateral approval and install an adapter
for the approved peer. Its Frappe hook `openpractice_patient_link_peer`
exports a dotted factory name. The factory receives a `LinkRoute` and
returns a peer that authenticates access, reads demographics by reference,
checks the displayed revision at exchange and can read back the original
result by its references. It must support linked demographics for a fresh
comparison after a changed record. For an existing chart, the adapter may
raise `RevisionRejected` during exchange or result lookup only when the
original link and message IDs identify a permanent no-write decision.
A missing response, timeout or ordinary conflict leaves the request pending.
After a verified rejection, compare again and confirm a fresh request.
Never use the test peer on a serving site.

The site operator selects that installed factory under
`registry_ehr_links[practice_id][office_id]` with exactly three keys,
`adapter`, `practice_issuer` and `ehr_issuer`. The issuers must match
the site's `ehr_exchange` practice and chart. Use the existing site journal
key and audit configuration. Keep the office entry absent until the peer
supports first-link results and replay. A revocation acknowledgement cannot
substitute for a link result. Linking alone never approves billing.

### Native openChart handoff

Use `open_practice.ehr_handoff.peer` for an admitted openChart pair. Both
sites must opt in with `handoff_enabled` and agree on the practice, chart,
`handoff_office` (practice and office IDs), and patient-link contract. The
chart operator assigns allowed targets or creation permission for each
synthetic subject. In the practice site's exchange settings, mirror only
approved creation grants in `handoff_subjects` by opaque practice patient ID
with `active` and `create` both set to JSON true. Without a matching grant
the practice offers comparison only. Keep both sites synchronized and reload
workers after changes. The chart integration user needs the
`OC Patient Link Integration` role. Keep the clinical signer separate.
Verify both sites' `documentation_status_pin` against the exact bytes of
`openpractice-ehr-documentation-status-1.0.schema.json` before testing.

Start with an unlinked registry patient. Compare the intended chart, then
confirm as the same authorized staff member. Check the saved result after
a lost reply. Reconcile the active link on both sites before mapping a
subscriber, provider, patient and scheduled encounter. Do not infer those
mappings from a name match.

For a wrapped, mapped visit, start documentation in openChart and reload
the schedule. An explicit unsigned response must hold preparation even if
the filing deadline has passed. A missing or mismatched status gives no
assurance of finality. Preparation requires a fresh matching final status
before the practice lock, rechecks the same visit under lock and still
checks the signed clinical facts for chart billing. After the clinician finalizes the chart, repeat preparation
and verify one draft for the visit, with no automatic charge or claim.

## Record a staff-grant revocation

An authorized site operator may deactivate an existing grant from offline Bench. Use the opaque grant reference and the named approver's active human roster reference in the same practice. Verify the approval through the practice's operating procedure before invoking the command. The journal stores the grant and roster references and a keyed scope commitment. A retry reconciles the existing event with the independent journal.

```sh
bench --site "$source_site" execute open_practice.registry.protective_effects.revoke_grant \
  --kwargs '{"practice_id":"practice-reference","grant_id":"grant-reference","operator_roster":"approver-roster-reference"}'
```

The registry records a delivery hold automatically when a contact decision opens or reopens work. The independent journal records the work scope, channel category, and hold decision. It omits destinations and contact reference inputs.

## Attest legacy holds on the trusted source

For a practice with work that predates signed work commitments, reconcile that work on the approved source. Use its independently recorded current checkpoint and the named operator's active human roster reference. Run this command through offline Bench with ingress and workers closed.

```sh
bench --site "$source_site" execute open_practice.registry.recovery.capture_legacy_inventory \
  --kwargs '{"practice_id":"practice-reference","operator_roster":"operator-roster-reference","expected_sequence":247,"expected_digest":"replace-with-the-independently-recorded-64-character-digest"}'
```

The command checks existing commitments before signing the uncovered inventory. It records only opaque identifiers and keyed digests. Save the resulting head independently as part of the trusted recovery checkpoints. Retrying with the same source head and operator reconciles an interrupted publication without a second inventory event. A quarantined restore cannot attest its own inventory.

## Replay registry protections

Supply the independently recorded checkpoint for the exact practice. On the isolated site, configure its original registry audit key and a protected path to the independent journal. Invoke the replay from a dedicated offline Bench process.

```sh
bench --site "$restore_site" execute open_practice.registry.recovery.replay_registry \
  --kwargs '{"practice_id":"practice-reference","expected_sequence":247,"expected_digest":"replace-with-the-independently-recorded-64-character-digest"}'
```

The command checks the trusted head and the entire supported audit suffix before making changes. Run the complete migration on the isolated site before replaying. The bench rehearsal injects a migration failure, verifies quarantine, and retries migration. Replay applies signed removal inventories, deactivates signed grants, and restores open delivery work with any stale channel approval cleared. It preserves the original event sequence and verifies the audit chain and protective state before committing. An identical rerun reports empty lists of newly applied events. Quarantine stays active after success.

## Verify all restored practices

Split decisions, charge reconciliation, owner notice delivery attempts, and recorded EHR and gateway intents publish signed work commitments. The journal contains opaque work references and keyed digests. Service dates, destinations, receipts, and other protected details stay in the encrypted database. If the earlier dump predates those database writes, use a newer trusted encrypted recovery point or the site's approved MariaDB point-in-time recovery procedure. Re-run verification against the independent source heads after the import. Repairing a held row from journal metadata alone cannot restore its protected evidence.

```sh
bench --site "$restore_site" execute open_practice.registry.recovery.verify_recovery_ready \
  --kwargs '{"checkpoints":{"practice-reference":{"expected_sequence":247,"expected_digest":"replace-with-the-independently-recorded-64-character-digest"}}}'
```

Supply a source head for every restored registry practice, including inactive practices. The readback checks exact audit and work state, requires coverage of the full supported work inventory, and makes no changes. A missing checkpoint, inventory mismatch, incomplete journal, or unknown intervening operation keeps the site in quarantine.

## Apply an approved release

The site operator verifies current authorization and delivery restrictions while ingress and workers remain closed. Record the release decision in the approved change record. From offline Bench, pass that record's opaque reference and the complete independently recorded source checkpoints.

```sh
bench --site "$restore_site" execute open_practice.registry.recovery.release_recovery \
  --kwargs '{"approval_ref":"approved-change-reference","checkpoints":{"practice-reference":{"expected_sequence":247,"expected_digest":"replace-with-the-independently-recorded-64-character-digest"}}}'
```

The command rechecks every practice under its database and journal locks and atomically installs a signed release receipt on this site. The receipt binds the release reference to the verified checkpoints. With ingress still blocked, start fresh web processes for the restored site. Verify that a named registrar can read the permitted record, revoked access still fails and the removed patient stays absent. Resume permitted access only after these checks pass. The isolated rehearsal uses synthetic staff and an inert worker task. Outbound integration workers require their own recovery evidence and approval.

