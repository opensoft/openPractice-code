#!/usr/bin/env bash
# Run from the private T026 harness after migration and before starting workers.
set -euo pipefail
bench=${1:?expected the disposable T026 bench name}
[[ "$bench" =~ ^openpractice-registry-t026-[0-9a-f]{16}-bench$ ]]
cd "$(dirname "$0")"
echo '2d1bcd6f04a0a9e7c378ef19d458375e25645b27b44fa206a1979529a88da2da  health.sha256' | sha256sum --quiet -c -
echo "STEP Installing HealthLinc on a second disposable Frappe site"
docker cp t026_healthlinc.py "$bench:/tmp/t026_healthlinc.py"
docker cp health.sha256 "$bench:/tmp/health.sha256"
docker exec "$bench" bash -euc '
  test ! -e sites/registry-recovery.localhost
  env/bin/python -c "import json; assert json.load(open(\"sites/registry.localhost/site_config.json\"))[\"registry_bench_acceptance\"] == 1"
  (cd apps/healthlinc && sha256sum --quiet -c /tmp/health.sha256)
  env/bin/python -c "import healthlinc, yaml; assert healthlinc.__version__ == \"0.1.0\""
  grep -qx healthlinc sites/apps.txt || printf "%s\n" healthlinc >> sites/apps.txt
  echo "STEP Confirmed bundled HealthLinc files"
  (cd sites; ../env/bin/python /tmp/registry_bench_acceptance.py create-site --site registry-recovery.localhost)
  bench --site registry-recovery.localhost install-app healthlinc
  bench --site registry-recovery.localhost migrate --skip-search-index
  (cd sites; ../env/bin/python -B /tmp/t026_healthlinc.py >/dev/null)
  bench --site registry.localhost list-apps --format json | env/bin/python -c "import json,sys; assert sorted(json.load(sys.stdin)[\"registry.localhost\"]) == [\"frappe\",\"open_practice\"]"
'
echo "STEP Verified HealthLinc source and separate site databases"
