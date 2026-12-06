# Registry restore in quarantine

Run a restore rehearsal on an isolated site with ingress blocked, no queue workers, and no live integration credentials. Enable `registry_recovery_quarantine` in the restored site's configuration before importing the database. The openPractice request hook replies with HTTP 503 and the worker hook refuses jobs on a quarantined site. Keep scheduler, email, and outbound workers offline for the whole rehearsal.

## Checkpoint and backup

Record the trusted sequence and digest for each practice from a healthy source. Keep the record and the independent audit journal outside the database backup. Store the original registry audit key and the database backup key separately in the site's approved secret store. A checkpoint taken from a restored copy cannot establish the current head.

```sh
bench --site "$source_site" execute open_practice.registry.audit.verified_checkpoint \
  --kwargs '{"practice_id":"practice-reference"}'
```

Take a full Frappe database backup with backup encryption enabled. Confirm that the result is encrypted before transferring it. The pinned Bench rehearsal verifies the encrypted dump, imports it into a fresh synthetic site, and verifies that Frappe reseals the file after import. Keep the database backup and the configuration backup in their approved storage. Configuration material can contain credentials.

## Replay patient removals

Supply the independently recorded checkpoint for the exact practice. On the isolated site, configure its original registry audit key and a protected path to the independent journal. Invoke the replay from a dedicated offline Bench process.

```sh
bench --site "$restore_site" execute open_practice.registry.recovery.replay_patient_removals \
  --kwargs '{"practice_id":"practice-reference","expected_sequence":247,"expected_digest":"replace-with-the-independently-recorded-64-character-digest"}'
```

The command checks the trusted head and the entire supported audit suffix before making changes. Run the complete migration on the isolated site before replaying. The bench rehearsal injects a migration failure, verifies quarantine, and retries migration. Replay applies only the signed removal inventories, removes the associated audit values and keys, and restores the original signed event pairs. It verifies the completed audit chain before committing. An identical rerun returns an empty list of newly replayed removals. Quarantine stays active after success.

A missing checkpoint, incomplete journal, unknown intervening operation, or mismatched record leaves the site held. Access-grant revocations and dispatch holds still require their own replay and acceptance before an operator can reopen a restored registry.

