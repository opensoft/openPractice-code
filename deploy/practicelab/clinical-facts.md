# Clinical facts exchange in QA

The cross-application suite exercises the openPractice receiver and the openChart publisher. It uses two loopback HTTP listeners with independent ledgers, generated credentials and synthetic patients. It needs no Frappe site, payer access or external services.

## Run the checks

Use Python 3.11 or later in a disposable environment with both candidate wheels installed. From the openPractice code root run

```sh
python -B deploy/practicelab/clinical_facts_qa.py
```

The QA run on December 12, 2026 passed all 21 scenarios using the PracticeLab Frappe v16 image. The suite checks the default intake-only capability, authorized signed encounter reads, both correction paths, historical withdrawals, repeated deliveries, races with pending reads and access revocation. It also verifies that no raw 2.0 response enters the legacy 1.0 adapter.

## Bindings and operating limits

- Each application ships the same `ehr_wire.py` and both canonical clinical-facts schemas from openPractice-spec commit `8af7ede49fd2360e06f77b43fd52ec71b9b8b88e`. The peers can install independently. Check the schema bytes and both channels' pins when changing the protocol.
- The host supplies a trusted `Channel` for a single verified link and a current authorization callback. Only return `active` for a current billing grant. Return `revoked` or `superseded` solely when historical pointer withdrawal is still authorized. Deny all other access. A link status alone cannot grant access.
- Clinical facts default to 1.0. Both endpoints must specify 2.0 and its exact pin to use it. A mismatched message fails without fallback. Patient-link remains at 1.0.
- The HMAC binds the request or notification to the tenant, ordered peers, subject, link, purpose, route and schema. Provision a separate random key per pair. The MAC provides no confidentiality. Keep the test transport on loopback. A deployed exchange would require private TLS, secret management and real integration identity authorization.
- openChart provides `billing_endpoint(publisher.respond)`. The receiver calls `Receiver.read(exchange)` for capabilities or `Receiver.read(exchange, encounter)` for the billing subset. The callable posts bytes and returns response bytes. Notifications go to `billing_endpoint(receiver.receive)`. Verify the response with `channel.unpack("receipt/" + event_id, response)`. Retry with the original source event UUID and exact packet.
- A correction replaces a known version. The corrected snapshot must pass a new authorized read. `affected_revisions` identifies the billing reviews that used a fact. `review_action` reports holds or suggests correction or void review for submitted work. No call issues, edits or voids a claim.
- The receiver records exact pointer hashes and sanitized receipts. The sender retains pointer-only packets to support exact retries. Treat the databases as sensitive even for pointer-only records. The test uses disposable local files.

## Before any shared-site activation

The intake-only publisher defaults to no billable facts. The synthetic clinician source exists only in the suite. The shared bench has no route or secret configured by this change. Owner approval of the companion specification, a governed clinician encounter source, deployment identity and link bindings, and transactional integration with Frappe authorization, outbox and claim review remain separate. Qualify storage, retention, maximum message size, and recovery before activation. The tests exercise two explicitly configured versions. They do not enable a live cutover, migrate historical data, or drain a 1.0 queue.
