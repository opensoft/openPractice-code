# Clinical facts exchange in QA

The cross-application suite exercises the openPractice receiver and the openChart publisher. It uses two loopback HTTP listeners with independent ledgers, generated credentials and synthetic patients. It needs no Frappe site, payer access or external services.

## Run the checks

Use Python 3.11 or later in a disposable environment with both candidate wheels installed. From the openPractice code root run

```sh
python -B deploy/practicelab/clinical_facts_qa.py
```

The initial QA run on December 12, 2026 used openPractice-code `9c9faa5` and openChart-code `76b83bd` and passed the original 21 scenarios on the PracticeLab Frappe v16 image. Later revisions expand the suite. The suite checks the default intake-only capability, authorized signed encounter reads, both correction paths, historical withdrawals, repeated deliveries, races with pending reads and access revocation. It also verifies that no raw 2.0 response enters the legacy 1.0 adapter.

## Bindings and operating limits

- Each application ships the same `ehr_wire.py` and both canonical clinical-facts schemas from openPractice-spec commit `8af7ede49fd2360e06f77b43fd52ec71b9b8b88e`. The peers can install independently. Check the schema bytes and both channels' pins when changing the protocol.
- The host supplies a trusted `Channel` for a single verified link and a current authorization callback. Only return `active` for a current billing grant. Return `revoked` or `superseded` solely when historical pointer withdrawal is still authorized. Deny all other access. A link status alone cannot grant access.
- Clinical facts default to 1.0. Both endpoints must specify 2.0 and its exact pin to use it. A mismatched message fails without fallback. Patient-link remains at 1.0.
- The HMAC binds the request or notification to the tenant, ordered peers, subject, link, purpose, route and schema. Provision a separate random key per pair. The MAC provides no confidentiality. Keep the test transport on loopback. A deployed exchange would require private TLS, secret management and real integration identity authorization.
- openChart provides `billing_endpoint(publisher.respond)`. The receiver calls `Receiver.read(exchange)` for capabilities or `Receiver.read(exchange, encounter)` for the billing subset. The callable posts bytes and returns response bytes. Notifications go to `billing_endpoint(receiver.receive)`. Extract `message_id` from the authenticated notification and verify the response with `channel.unpack("receipt/" + message_id, response)`. Retry with the original source event UUID and unchanged body.
- A correction replaces a known version. The corrected snapshot must pass a new authorized read. `affected_revisions` identifies the billing reviews that used a fact. `review_action` reports holds or suggests correction or void review for submitted work. No call issues, edits or voids a claim.
- The receiver records exact pointer hashes and sanitized receipts. The sender stores delivery identifiers, timestamps and digests for exact retries. Treat the databases as sensitive even for pointer-only records. The test uses disposable local files.

## Before any shared-site activation

The adapter suite uses a synthetic clinician source. The separate installed-site exercise below covers native billing, the outbox and cutover controls. Neither test grants permission to enable real clinical traffic. Qualify identity bindings, storage, retention, payload limits and recovery in the target environment before activation.

## Manual charges on a signed test link (EB-17)

The practice operator turns on `open_practice_manual_charge_entry = "linked"`
only on the synthetic test site. Under the verified link, map each exact
encounter from `encounters` in `billing_visits`. Use an explicit date from
the authorized appointment. Never infer a visit from a day or patient alone.

```json
{
  "billing_visits": {
    "synthetic-encounter-1": {
      "appointment_id": "visit-synthetic-1",
      "service_date": "2026-11-20",
      "practice_id": "practice-synthetic",
      "office_id": "office-synthetic",
      "patient_id": "patient-synthetic"
    }
  }
}
```

These are private practice-side test identifiers. No change to either wire
contract is required. On an unbooked test site without a registry, use only
`service_date` under the exact encounter and enter that reference on the
manual case. Keep the verified subscriber and encounter on the same link.

On a wrapped registry visit, **Prepare flu test claim** checks support on
demand. The list makes no chart calls. A signed negative capability opens an
empty manual draft. Enter codes from clinician-signed documentation and
confirm finality before saving charges. Each save and approval checks the
capability again. A positive result routes a new visit to the signed chart
and leaves service lines for the biller. Lack of diagnoses, a timeout, or
an unsigned response never enables manual entry. Approved manual evidence
remains manual after a capability change.

## Staff review of a signed correction (EB-15)

Migrate the practice site before accepting signed corrections. The receipt and
its exact superseded and replacement pointer hashes are stored together.
Earlier receipts have no verified pointer index. Never infer one from a
diagnosis comparison or the general hold status.

For a linked test case, the practice designates a reviewer in the server-side
link's `claim_review` object with `practice_id`, `office_id` and `roster_id`.
The roster must have current `patient.read` and `billing.claim.review` grants
for that office. The reviewer also needs the normal billing roles, site
operator permission and access to this uploaded case and its frozen pair.
When a registry subscriber is bound, the office and practice must match it.
Missing authority keeps the action closed.

Use **Review clinical change** on the uploaded case, select **Request correction**
and confirm. **Claim follow-up** on the batch shows the submitted diagnoses
for the recorded request. This creates staff work only. It sends nothing,
offers no void for a correction and never changes the submitted file.
A signed correction requires an active link. On an ended link, only an
explicit historical withdrawal entitlement permits local review of an
accepted withdrawal. A paused link denies both. No chart read is made.
A withdrawal of a fact on this submission
takes precedence over an undecided correction. Staff may then request either
a correction or a void. A later event never replaces a recorded decision.
The original signed receipt and matching withdrawn pointer remain necessary
even after the sender and receiver retire the replay response. Migrate before
enabling this feature. Unindexed historical holds require separate review.

## Private integration exceptions (EB-15, F-2 proposed)

On the practice site only, bind `ehr_exchange.exception_scope` to the configured
`tenant`, the `practice` issuer and the corresponding `registry_practice` ID.
Use the same tenant and issuer values as the pair. Never reuse a ledger tenant
for another practice. Without this binding the view is closed. The receiver
continues to count independently of the operator assignment.

Give exactly one active human Registry Roster Binding in that practice an
active practice-wide `billing.integration.operate` grant (no office). Send
that person the private path `/integration-exceptions`. A billing signer,
office grant or service account alone gives no access. To transfer access,
retire the previous grant and activate its replacement in one transaction.
Conflicting assignees block disclosure. The page rechecks access on every
read and shows only the stored period and count. Check the publisher's
admitted codes if exceptions appear. This does not adopt a reporting period,
change admission or enable any external traffic.

## Frappe site connection

This integration is opt-in. With no `ehr_exchange` settings the background tasks do nothing. The site adapters require Frappe with MariaDB, its password encryption service, requests and cryptography with Ed25519 support. Configure only one ordered pair per site. Run the site migration after adding the binding so the site creates its own `ehr_*` tables. No clinical tables are shared. Keep the integration accounts, signing authority and billing staff separate.

- Both sites need the same tenant, stable `chart` and `practice` issuer IDs, the two approval public keys in `approvers`, distinct per-pair `transport_key` and `link_key` values, and the independently pinned `patient_link_pin`. Supply credentials from protected server configuration. Never put signing keys on either app.
- Each site needs its own `role`, `local_site`, `peer_site`, private HTTPS `origin`, inbound `integration_user`, outbound `peer_token`, `operator_role`, `operators` mapping of users to opaque signers and `link_operators` list. Plain HTTP is limited to 127.0.0.1 between localhost test sites.
- The server's `links` map contains already verified UUIDs, `patient`, `subscriber`, unique `encounters` and current `billing_access`. Provisioning or matching patients is outside this connection. An ended link only permits historical withdrawals if explicitly authorized on each side. A paused link denies even these. Revocation and its receipt stay on patient-link 1.0.
- The chart clinician calls `open_chart.ehr_site.sign` by authenticated POST with the encounter, stable source event UUID and full confirmed billing snapshot. The server supplies the signer and time. Corrections advance the encounter version and identify superseded resources. `withdraw` accepts exact previously published pointers. A submitted intake alone never publishes a claim or a clinical fact.
- `open_practice.ehr_site.review` reads through the billing controller's source. `review_status` returns the review action for a prior revision. A connected site never falls back to mock data after a failed read. No integration notification issues or voids a claim.

## Delivery and handoff

The clinician update, source event identity, version history and encrypted outbound envelope commit together. The scheduled dispatcher leases work for 90 seconds. Transport retries preserve the body and message ID with exponential delays capped at one hour. After eight failed attempts, the row is held. A permitted local operator can redrive a retryable row under its original identity. Investigate blocked or uncertain receipts before closure. Never mint a replacement ID. A successful receipt removes the outbound body. Retain the comparison hashes, receipts, history and approval audit through the agreed retry, recovery and retention windows.

The `ehr_admission` module verifies two Ed25519 signatures over the canonical record with the `ehr-admission-v1` prefix and a NUL separator. Keep `current_record` on independently managed read-only storage outside the site backup. Use the same signed checkpoint on both peers. Local administrative installation is separate from the delivery API. The applications cannot sign or publish approvals.

1. Start with a reconciled legacy record and the exact pinned schemas. Any known prototype deliveries must be accounted for first. Never infer that an unobserved queue is empty.
2. Stage the matching frozen inventory on both peers. It includes at most 1,000 distinct unclosed 1.0 IDs with scope, sanitized digest and expiration. A mismatch, a pending read, an unresolved withdrawal or an incompatible identity blocks the transition. Reads and changes serialize on the local peer row. A site with a staged record that differs from the current external record refuses clinical traffic.
3. The external authority may publish a checkpoint only after independently verifying both installations. In the frozen state new work queues for 2.0 but cannot dispatch. A separately approved drain record enables that work and admits only eligible original 1.0 deliveries. Patient-link revocations and receipts use their own version and key.
4. Retirement requires a signed disposition for every member and matching local evidence. After recovery compare both peers with the authoritative checkpoint, reconcile any missing post-backup receipts, and verify matching outbox IDs before reopening traffic. A checkpoint digest alone cannot establish that a same-phase snapshot contains every later delivery.

## Recovery and review on an installed site

Both custodians stage the signed candidate with `ehr_admission.install(proof)`. The pending proof is separate from the current checkpoint. A staged site pauses clinical traffic until the external record matches. Once published, call install again on both sites to commit the checkpoint and verify the audit entries. A site operation observing publication can also complete this step.

If membership changes before publication, suspend external publication on both peers. With the previous witness still current, a local custodian calls `abort_stage(proof)` for the exact pending candidate on each staged site. Confirm the prior phase and the recorded abort, inventory both peers again and obtain fresh signatures on a new candidate. The aborted revision cannot be staged again. Never roll back a published checkpoint.

A receipt arriving after the deadline can confirm an earlier acceptance. After expiry there is no clinical replay or receipt lookup API. For a lost reply, custodians compare the exact scoped outbox ID, version and digest with the local receiver receipt. In the next jointly signed drain or retirement record, set the disposition to accepted and carry the receiptâ€™s original UTC timestamp verbatim in `recovered`, keyed by the original ID. Keep this mapping in later checkpoints. Both installations verify the evidence before publication. The sender only finalizes the reconciliation after publication. An unaccepted expired correction closes with a signed expired disposition. Its pending clinical history remains separate from the retired delivery.

A withdrawal can be accepted for transport while its clinical review is open. A billing operator investigates each unresolved event against the available evidence and documents the review. Run `open_practice.ehr_site.resolve_unseen(uid, event, target, evidence)` locally as that operator, passing the original link ID, wire event ID, exact pointer and the separate review record UUID. The operation requires the matching receipt. Commit and verify the retained pointer, operator hash, evidence UUID and resolution time. An identifiers-only exception cannot establish a clinical guard. The original withdrawal remains effective for facts with independent provenance. A pointer with billing evidence requires the billing workflow.

Use `withdraw` with `reason="entered_in_error"` only for a single current Condition or Procedure entered in error on an active link. All other withdrawals use `withdrawn`. Retain the same event and reason on retry. A partial withdrawal preserves the other signed facts. If it leaves a diagnosis rank gap, sign a corrected version with consecutive ranks before another billing read. A billing review checks the encounter, revision, accessible cases and evidence of portal transmission. Staff decide how to handle an affected submission.

Patient-link revocations retry independently. The first revocation stores its effective end in Unix seconds. If a pre-existing row has no recorded time, reconcile it against historical evidence before relying on that date.

## Retire a withdrawal reply

Keep the full reply by default. Eight failures, a held row, elapsed time or a missing queue are insufficient. The openChart custodian verifies the exact scoped original message ID and sanitized binding in its own durable outbox, status `accepted`, acceptance time present, lease and envelope cleared, with no remaining retry, redrive or recovery obligation. The practice custodian compares the local receipt and retains the closure independently for recovery. Resolve uncertainty under the original ID before signing. A legacy inventory entry must also be closed as accepted in the current checkpoint.

Both custodians sign the bytes `ehr-withdrawal-retirement-v1` followed by one NUL and canonical `ehr_wire.encode` of a record with exactly these fields.

- `pair` is the existing admission pair digest. `ledger` is `site` (or `registry` for the separate isolated journal).
- `event` is the canonical lowercase message UUID. `content` is the local sanitized comparison digest and `accepted` the verbatim UTC receipt timestamp.
- `disposition` is `accepted_retry_and_redrive_closed`.

Use the separate Ed25519 admission authorities. Never provide private keys to either application. A practice operator calls `open_practice.ehr_site.retire_withdrawal(event, signatures)` locally with only the two base64 signatures keyed by `chart` and `practice`. Commit the receipt and audit together or roll back on error. The signatures attest to the custodians’ checks. The receiver makes no remote queue query. Reconcile the independent retirement evidence and reapply missing retirements to a restored ledger before allowing traffic.

An admitted equivalent retry then gets only `{"action":"outcome_retired"}`. An unexpected retry from an outstanding sender requires reconciliation. Never mark this code as a fresh acceptance. Keep the original receipt identity, sanitized comparison, acceptance time, clinical guards and billing review evidence. Never delete the acceptance row or reuse its identity.

## Isolated qualification

Run `deploy/practicelab/ehr_site_qa.py` from the practice code package only in a disposable QA bench. It requires the two freshly migrated and unbound localhost sites named in the script, an empty exchange ledger, normal Python execution without optimization, both packages importable, local MariaDB and Redis, a private temporary `/qa` directory and `QA_EHR_DISPOSABLE=1`. It checks both sites before creating the local tables. It provisions synthetic actors and keys, writes local test configuration, runs both HTTP sites and starts a separate sender process. Use a fresh bench for another run. Do not run this script on a shared site. It grants no real peer admission.


## Ledger and retry behavior

A link UUID has one canonical spelling. Each signed fact version binds to one content digest within its scope. A correction can name a successor before its signed read. The successor stays ineligible until the read confirms its content. A superseded pointer remains retractable if a correction never arrived. An unmatched in-flight withdrawal returns a reconciliation flag. If every pending read ends without a matching fact, the receiver records the unresolved pointer hash.

Reuse the source event UUID on retry. Each destination has its own persistent wire message ID. Read that ID from the authenticated notification when verifying the receipt. The publisher reconstructs the original body from the supplied event and stored delivery metadata, verifies its digest and signs it with the current authorized key. Retry with the original schema and pin. A changed payload, peer scope or version cannot take over an existing delivery.

Use fresh qualification ledgers. The adapters refuse the earlier prototype databases because their hashed identities cannot be safely reconstructed. Preserve any such ledger for reconciliation. No shared-site migration is included.

If an initial response was lost, or the first correction arrives before a full read, an unknown predecessor cannot establish provenance on its own. On a signed `read_corrected_facts` response with `retry: true`, request the current authorized signed snapshot, then retry the original notification. This response confirms no acceptance. A mixed batch commits all holds and unverified pointer relationships together. Known older revisions immediately go on hold. Only a signed snapshot can supply missing content. A retry must use the same delivery identity and content. For several missed versions, replay the corrections from the newest verified successor back toward the oldest. An embedded predecessor in that snapshot records lineage only. A withdrawal of the prior version does not invalidate the verified successor. If a signed correction skips an intermediate version, the receiver compares version numbers within that scoped resource and puts stale evidence on hold. A later delivery can fill the missing relationship. The ledger stores exact version numbers alongside pointer hashes.

For review of an ended link, the host can provide `Receiver(..., authorize_review=...)` with an independent local staff permission check for the exact scope. Only an explicit true result grants access to review identifiers and advisory actions. It confers no access to clinical reads or release eligibility.
