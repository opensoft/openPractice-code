# Clinician single sign-on in disposable QA

Feature 005 extends the [two-site qualification](openchart-sites.md). Start with an empty practice site. Use the same private bench, worker, sites directory and Chromium launcher as feature 004. Use synthetic records only.

## Fixture

1. Start a fresh Keycloak 26.8.2 on the internal test network. The make function in openchart_keycloak_fixture.py generates a new realm, clinician subject, TLS authority, client credentials and browser pin for each run. It returns app and identity files in memory. The launch function stages the latter on private temporary storage and imports the realm at startup. The practice client is confidential. The separate registration service can create clients in this test realm.
2. Stage the generated qa-oidc.json with owner-only access under /workspace on the disposable app container. Trust the temporary public CA in the QA app and pin the temporary server public key in the test browser. Keep identity fixtures and browser logs out of receipts.
3. Set QA_EHR_DISPOSABLE=1 and QA_CLINICIAN_SSO=1 in the disposable acceptance process. Run openchart_sites_qa.py from the bench sites directory. The provisioning worker registers one confidential chart client and its exact redirect URI as each owner starts their chart site. A failed registration stops provisioning.
4. The test creates a synthetic provider with an accepted practice membership in each office and an existing Keycloak identity link. No chart user exists for them at the start. The browser signs in at /start, visits My Practice, opens each chart workspace and reopens the first. Each return link restores the selected practice while membership is current. The test removes the first membership, reloads the protected page and checks the second office again.
5. Verify the clinician-sso result and remove the disposable containers, volumes and internal network. Retain only the redacted receipt and source digests.

## Scope

The workspace displays the authorized practice and clinician role. Clinical editing, signing authority and billing are independent. Existing sign-in and an accepted membership are required. The action does not enroll a new provider in a practice. The profile is restricted to synthetic sites on loopback and the isolated identity.test issuer. No shared issuer, public callbacks or hosted release are configured here.
