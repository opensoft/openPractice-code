# Start with openChart in My Practice

This pilot connects **one saved practice to one dedicated synthetic QA chart site**.
The owner starts the workspace from Practice overview. The server sends an
opaque practice reference derived from the saved setup, its stable request ID
and the admitted pair. The two databases retain the same workspace ID and an
opaque reference to the initiating owner. A retry after a lost response
recovers that workspace. A different practice cannot reuse the slot.

## Environment

Use empty, disposable Frappe sites. Install the matching openChart change and
run migrations on both sites. The normal bilateral clinical-facts admission
must be current and on 2.0 with 1.0 retired. Set `workspace_mode` to
`synthetic-qa` within each site's server-owned `ehr_exchange`, with a
`SYN-` tenant and empty `links`. Enable PracticeLab on the practice site.
The existing credentials, approved endpoint, billing operator and clinician
are site infrastructure. They never pass through the browser. Leave shared
pairs with existing links unchanged. The option is hidden by default.

Starting a workspace creates **no patient, chart signature or billing case**.
It does not create a Frappe site or provision clinical users. Billing roles
are separate from practice ownership. Use one dedicated QA pair per practice.

## Native test

Run `openchart_start_qa.py` in place of `ehr_site_qa.py` on that harness's
two fresh localhost sites with the isolated Chromium runner. The fixture
generates its own temporary approvals and site credentials. It configures no
patient or encounter links. Set `QA_START_RETRY=1` on a separate fresh run
to roll back the local transaction after openChart has committed.

1. Create synthetic owners and save two practice setups through the normal
   setup service. Check authorization before either owner clicks.
2. Sign in as one owner, click **Start with openChart** in Chromium, reload,
   and compare the two durable workspace records. Refuse the other practice.
3. Use the existing registrar API to give a synthetic chart patient the
   rehearsal subscriber identifier. The practice's designated test biller
   calls `open_practice.openchart_setup.prepare_synthetic_visit` with the
   saved practice name. The peers resolve the identifier and generate one
   encounter link. An unregistered or ambiguous patient must stay on hold.
4. Refuse billing before signing. Submit a confirmed diagnosis as the named
   clinician through the native chart API. Read the signed revision in
   openPractice and submit one internal billing case. Expect zero claim
   batches. No payer or external clinical service is contacted.

The visit helper is limited to the first synthetic rehearsal subscriber and
one visit per workspace. It is separate from owner activation. General
patient enrollment, additional visits, clinical UI, and pooled site allocation
are outside this pilot.
