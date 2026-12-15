# Start with openChart for multiple practices

Feature 004 gives a single disposable openPractice QA hub a site per practice.
The [original dedicated pair](openchart-start.md) remains available on its own
configuration. These two operating modes are mutually exclusive.

## Owner experience

On My Practice, select a practice you own and choose **Start with openChart**.
Creating the site can take several minutes. The browser shows progress and
can be closed. The owner can return to the same dashboard. Refreshing, clicking
again or retrying a request preserves the original allocation. **Connected**
requires a confirmed workspace on the matching site. The owner does not have
to enter a hostname, credentials or identifiers. Provider membership alone
grants no provisioning rights.

## QA environment

Use the disposable Frappe bench from the clinical exchange acceptance harness.
Start with only the empty practice-qa.localhost site and both apps available
to the bench. Run openchart_sites_qa.py from its sites directory with the same
QA data store, Chromium launcher and private test network as the first pilot.
The test opts into synthetic-sites-v1, starts the worker and uses two owner
sessions. No chart site is preallocated.

The standalone QA process openchart_provision.py polls the committed requests.
A worker claims a row, creates a site with the native new-site command,
installs open_chart, generates test peers and completes the signed 2.0
admission sequence. It uses the platform's database creation capability.
The web endpoint accepts a saved practice ID only. It never accepts commands,
credentials or site names.

The worker reserves an opaque host and database name derived from a saved
practice's stable reference. Each chart gets its own integration account,
keys, local patient records and signed workspace. Each practice-side
billing operator and callback account selects one connected pair.
The synthetic visit helper still exercises one visit per workspace.

## Failure handling and boundaries

A caught installation fault leaves a failed reservation for review.
An abrupt worker exit after claiming a job can leave it provisioning.
Do not reuse a partially installed site. On this disposable bench,
inspect the failed stage and repeat the qualification on fresh storage.
The test runner removes its own labeled resources.

This harness assumes a single QA worker, a local loopback exchange and
synthetic registrations. The databases share a MariaDB server and the sites
share a Frappe bench. Per-site staff login enrollment, off-host transport,
orphan recovery and hosted rollout need separate qualification.
