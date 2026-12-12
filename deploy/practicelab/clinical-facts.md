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

The intake-only publisher defaults to no billable facts. The synthetic clinician source exists only in the suite. The shared bench has no route or secret configured by this change. Owner approval of the companion specification, a governed clinician encounter source, deployment identity and link bindings, and transactional integration with Frappe authorization, outbox and claim review remain separate. Qualify storage, retention, maximum message size, and recovery before activation. The tests exercise two explicitly configured versions. They do not enable a live cutover, migrate historical data, or drain a 1.0 queue.

## Ledger and retry behavior

A link UUID has one canonical spelling. Each signed fact version binds to one content digest within its scope. A correction can name a successor before its signed read. The successor stays ineligible until the read confirms its content. A superseded pointer remains retractable if a correction never arrived. An unmatched in-flight withdrawal returns a reconciliation flag. If every pending read ends without a matching fact, the receiver records the unresolved pointer hash.

Reuse the source event UUID on retry. Each destination has its own persistent wire message ID. Read that ID from the authenticated notification when verifying the receipt. The publisher reconstructs the original body from the supplied event and stored delivery metadata, verifies its digest and signs it with the current authorized key. Retry with the original schema and pin. A changed payload, peer scope or version cannot take over an existing delivery.

Use fresh qualification ledgers. The adapters refuse the earlier prototype databases because their hashed identities cannot be safely reconstructed. Preserve any such ledger for reconciliation. No shared-site migration is included.

If an initial response was lost, or the first correction arrives before a full read, an unknown predecessor cannot establish provenance on its own. On a signed `read_corrected_facts` response with `retry: true`, request the current authorized signed snapshot, then retry the original notification. This response confirms no acceptance. A mixed batch commits all holds and unverified pointer relationships together. Known older revisions immediately go on hold. Only a signed snapshot can supply missing content. A retry must use the same delivery identity and content. For several missed versions, replay the corrections from the newest verified successor back toward the oldest. An embedded predecessor in that snapshot records lineage only. A withdrawal of the prior version does not invalidate the verified successor. If a signed correction skips an intermediate version, the receiver compares version numbers within that scoped resource and puts stale evidence on hold. A later delivery can fill the missing relationship. The ledger stores exact version numbers alongside pointer hashes.

For review of an ended link, the host can provide `Receiver(..., authorize_review=...)` with an independent local staff permission check for the exact scope. Only an explicit true result grants access to review identifiers and advisory actions. It confers no access to clinical reads or release eligibility.
