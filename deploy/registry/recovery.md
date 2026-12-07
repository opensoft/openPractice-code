# Registry restore in quarantine

Run a restore rehearsal on an isolated site with ingress blocked, no queue workers, and no live integration credentials. Enable `registry_recovery_quarantine` in the restored site's configuration before importing the database. The openPractice request hook replies with HTTP 503 and the worker hook refuses jobs on a quarantined site. Keep scheduler, email, and outbound workers offline for the whole rehearsal.

## Checkpoint and backup

Record the trusted sequence and digest for each practice from a healthy source. Keep the record and the independent audit journal outside the database backup. Store the original registry audit key and the database backup key separately in the site's approved secret store. A checkpoint taken from a restored copy cannot establish the current head.

```sh
bench --site "$source_site" execute open_practice.registry.audit.verified_checkpoint \
  --kwargs '{"practice_id":"practice-reference"}'
```

Take a full Frappe database backup with backup encryption enabled. Confirm that the result is encrypted before transferring it. The pinned Bench rehearsal verifies the encrypted dump, imports it into a fresh synthetic site, and verifies that Frappe reseals the file after import. Keep the database backup and the configuration backup in their approved storage. Configuration material can contain credentials.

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

Supply a source head for every restored registry practice, including inactive practices. The readback checks exact audit and work state, requires coverage of the full supported work inventory, and makes no changes. A missing checkpoint, inventory mismatch, incomplete journal, or unknown intervening operation keeps the site in quarantine. Keep ingress and workers closed while operators verify current authorization and delivery restrictions before release. Other integration controls require their own recovery evidence before their workers resume.

