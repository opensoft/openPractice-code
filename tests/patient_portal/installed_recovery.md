# T026 installed transaction rehearsal

Run once on a freshly seeded disposable Frappe 16 registry bench with the
two synthetic practices. Use the app from the same revision. The site must
be `registry.localhost`, with the registry acceptance flag, the independent
audit anchor, and the existing bench helper at `/tmp/registry_bench_acceptance.py`.

From the code root, in the local registry bench runner after **seed** and
**migrate**, before teardown, with its existing bench container variables, run

```bash
docker cp tests/patient_portal/t026_store.py "$bench:/tmp/t026_store.py"
docker cp tests/patient_portal/installed_recovery.py "$bench:/tmp/t026.py"
docker exec --workdir "$bench_path/sites" "$bench" "$bench_path/env/bin/python" -B -u /tmp/t026.py
docker cp tests/patient_portal/installed_billing.py "$bench:/tmp/installed_billing.py"
docker exec --workdir "$bench_path/sites" "$bench" "$bench_path/env/bin/python" -B -u /tmp/installed_billing.py
```

The parent must exit successfully and print a single `RESULT` record.
The follow-up must print PASS for six changes reversed between reads.
Each earlier payment link stays retired. A delayed confirmation and its
retry leave one held event, the outstanding amount and no new receipt.
The runner owns removal of its disposable site. The fixture creates its
own InnoDB tables and deliberately has no reset or shared-site mode.

The fixture uses real Frappe contact decisions, grants and audit evidence.
The portal command and the registry owner use the same connection under the
practice lock. A child process exits before the database commit, another
between the commit and publication of the independent anchor. The parent
checks both stores after reconnecting, detects the outstanding audit tail,
then verifies that replaying it twice has the same effect as replaying once.
Two more exits check a simulated payment before commit and after commit with
the response lost. Retrying must return the stored receipt without another
posting, document or audit entry.

An independent writer also replaces a pending synthetic cancellation while
the staff reader holds an older repeatable-read snapshot. Both stale approval
and stale decline must leave the new request pending. The fixture seeds the
requests directly and exercises the staff decisions through the portal owner.
Native Desk scheduling is covered separately by the installed browser tests.

Delivery is held in memory until the command succeeds. The fixture has no
external delivery, processor connection or portal login. It does not cover
a durable delivery queue or a hosted upgrade.
