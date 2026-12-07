#!/usr/bin/env bash
set -euo pipefail

if [[ $(uname -s) != Linux ]]; then
  printf '%s\n' 'The pinned registry bench requires a Linux Docker runner.' >&2
  exit 1
fi

cd "$(dirname "${BASH_SOURCE[0]}")/../.."
lock=deploy/registry/runtime-lock.yml
acceptance=tests/registry/bench_acceptance.py
site=registry.localhost
bench_path=/home/frappe/frappe-bench

lock_value() {
  awk -v key="$1" '
    $0 ~ "^[[:space:]]*" key ":[[:space:]]" {
      sub(/^[^:]*:[[:space:]]*/, "")
      sub(/\r$/, "")
      gsub(/^"|"$/, "")
      print
      found++
    }
    END { if (found != 1) exit 1 }
  ' "$lock"
}

platform=$(lock_value platform)
base_image=$(lock_value base_image)
mariadb_image=$(lock_value mariadb)
redis_image=$(lock_value redis)
expected_frappe=$(lock_value frappe_version)
expected_python=$(lock_value python_version)
expected_bench=$(lock_value bench_version)
idle_expiry=$(lock_value idle_expiry)
expected_apps=$(awk '
  /^  site_apps:[[:space:]]*$/ { listing=1; next }
  listing && /^    - / { sub(/\r$/, "", $2); print $2; next }
  listing { exit }
' "$lock")

for image in "$base_image" "$mariadb_image" "$redis_image"; do
  if [[ ! $image =~ @sha256:[0-9a-f]{64}$ || $image == *[[:space:]]* ]]; then
    printf 'The runtime lock must contain a digest-pinned image: %s\n' "$image" >&2
    exit 1
  fi
done

work=$(mktemp -d)
suffix="${work##*.}"
prefix="openpractice-registry-${suffix,,}"
db="$prefix-db"
redis="$prefix-redis"
bench="$prefix-bench"
network="$prefix-net"
test_image="$prefix:bench"

cleanup() {
  local result=$?
  set +e
  if (( result != 0 )); then
    docker exec "$bench" sh -c 'if test -f /tmp/registry-http.log; then tail -80 /tmp/registry-http.log; fi'
    docker logs --tail 35 "$db"
  fi
  docker rm -f -v "$bench" "$redis" "$db" >/dev/null 2>&1
  docker network rm "$network" >/dev/null 2>&1
  docker image rm "$test_image" >/dev/null 2>&1
  rm -rf -- "$work"
  exit "$result"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

printf 'Source revision: %s\n' "$(git rev-parse HEAD)"
printf 'Pinned platform: %s\nFrappe image: %s\nMariaDB image: %s\nRedis image: %s\n' \
  "$platform" "$base_image" "$mariadb_image" "$redis_image"

# Limit the build context to installable source. Inject the HTTP probe only
# into the disposable bench after the app is installed.
cp pyproject.toml "$work/"
cp -R src "$work/"
docker build --platform "$platform" --pull \
  --file deploy/registry/Bench.Dockerfile \
  --build-arg "BENCH_IMAGE=$base_image" --tag "$test_image" "$work"

export REGISTRY_DB_ROOT_PASSWORD
REGISTRY_DB_ROOT_PASSWORD=$(openssl rand -hex 24)
export REGISTRY_TEST_PASSWORD
REGISTRY_TEST_PASSWORD="Aa1!$(openssl rand -hex 24)"
if [[ ${GITHUB_ACTIONS:-} == true ]]; then
  printf '::add-mask::%s\n' "$REGISTRY_DB_ROOT_PASSWORD" "$REGISTRY_TEST_PASSWORD"
fi

browser_port=()
network_options=(--internal)
if [[ -n ${REGISTRY_BROWSER_PYTHON:-} ]]; then
  test -f "$work/src/open_practice/public/registry_staff/flutter_bootstrap.js"
  browser_port=(-p 127.0.0.1::8000)
  network_options=()
fi
docker network create "${network_options[@]}" "$network" >/dev/null
docker run -d --platform "$platform" --name "$db" --network "$network" --network-alias db \
  -e MARIADB_ROOT_PASSWORD="$REGISTRY_DB_ROOT_PASSWORD" "$mariadb_image" \
  --character-set-server=utf8mb4 --collation-server=utf8mb4_unicode_ci >/dev/null
docker run -d --platform "$platform" --name "$redis" --network "$network" --network-alias redis \
  "$redis_image" >/dev/null
docker run -d --platform "$platform" --name "$bench" --network "$network" "${browser_port[@]}" \
  -e REGISTRY_DB_ROOT_PASSWORD -e REGISTRY_TEST_PASSWORD "$test_image" sleep infinity >/dev/null

printf '%s\n' 'Wait for database and cache readiness.'
docker exec "$bench" bash -euc '
  for attempt in {1..45}; do
    if mariadb -h db -uroot -p"$REGISTRY_DB_ROOT_PASSWORD" -Nse "SELECT 1" >/dev/null 2>&1; then
      exit 0
    fi
    sleep 2
  done
  echo "MariaDB did not accept SQL connections from the bench." >&2
  exit 1
'
docker exec "$redis" sh -euc '
  for attempt in $(seq 1 20); do
    if test "$(redis-cli ping 2>/dev/null)" = PONG; then exit 0; fi
    sleep 1
  done
  echo "Redis did not respond to PING." >&2
  exit 1
'

actual_frappe=$(docker exec "$bench" env/bin/python -c 'import frappe; print(frappe.__version__)')
actual_python=$(docker exec "$bench" env/bin/python -c 'import platform; print(platform.python_version())')
actual_bench=$(docker exec "$bench" bench --version)
printf 'Running Frappe %s, Python %s, Bench %s\n' "$actual_frappe" "$actual_python" "$actual_bench"
[[ $actual_frappe == "$expected_frappe" && $actual_python == "$expected_python" && $actual_bench == "$expected_bench" ]] ||
  { echo 'Bench runtime versions differ from runtime-lock.yml.' >&2; exit 1; }

printf '%s\n' 'Create fresh synthetic site, install open_practice, and migrate.'
docker exec "$bench" bash -euc '
  site=$1
  bench set-config -g db_host db
  bench set-config -g redis_cache redis://redis:6379/0
  bench set-config -g redis_queue redis://redis:6379/1
  bench set-config -g redis_socketio redis://redis:6379/2
  printf "%s\n" frappe open_practice > sites/apps.txt
  bench new-site "$site" --mariadb-user-host-login-scope=% \
    --db-root-password "$REGISTRY_DB_ROOT_PASSWORD" --admin-password "$REGISTRY_TEST_PASSWORD"
  bench --site "$site" set-config -p open_practice_practicelab 1
  bench --site "$site" install-app open_practice
  bench --site "$site" set-config -p registry_bench_acceptance 1
  mkdir -m 700 /home/frappe/registry-audit-anchor
  python_audit_key=$(env/bin/python -c "import secrets; print(secrets.token_hex(32))")
  bench --site "$site" set-config registry_audit_key "$python_audit_key"
  bench --site "$site" set-config registry_audit_anchor_dir /home/frappe/registry-audit-anchor
  bench use "$site"
' _ "$site"

docker exec "$bench" bench --site "$site" list-apps --format json |
  python3 -c '
import json
import sys

site, expected = sys.argv[1:]
apps = json.load(sys.stdin)[site]
if sorted(apps) != sorted(expected.splitlines()):
    raise SystemExit(f"Unexpected apps installed on {site}: {apps!r}")
print("Installed apps verified on {}: {}".format(site, ", ".join(apps)))
' "$site" "$expected_apps"

docker cp "$acceptance" "$bench:/tmp/registry_bench_acceptance.py"
docker exec "$bench" cp /tmp/registry_bench_acceptance.py \
  apps/open_practice/src/open_practice/registry/_bench_acceptance.py
docker exec --workdir "$bench_path/sites" "$bench" "$bench_path/env/bin/python" /tmp/registry_bench_acceptance.py seed \
  --site "$site" --sites-path "$bench_path/sites" --idle-expiry "$idle_expiry"

# Fresh installs may mark historical patches as run. Invoke the upgrade patch on the legacy fixture.
docker exec "$bench" bench --site "$site" execute open_practice.patches.bind_registry_practices.execute
docker exec "$bench" bench --site "$site" migrate --skip-search-index
docker exec --workdir "$bench_path/sites" "$bench" "$bench_path/env/bin/python" /tmp/registry_bench_acceptance.py setup-binding \
  --site "$site" --sites-path "$bench_path/sites"

if [[ -n ${REGISTRY_BROWSER_PYTHON:-} ]]; then
  docker exec "$bench" ln -sfn "$bench_path/apps/open_practice/src/open_practice/public" sites/assets/open_practice
  docker exec -d "$bench" bash -c '
    exec bench --site "$1" serve --port 8000 --noreload >/tmp/registry-http.log 2>&1
  ' _ "$site"
else
  docker exec -d "$bench" bash -c '
    exec env/bin/gunicorn --chdir sites --bind 127.0.0.1:8000 --workers 2 frappe.app:application \
      >/tmp/registry-http.log 2>&1
  '
fi
docker exec "$bench" curl --fail --silent --show-error --retry 25 --retry-all-errors --retry-delay 2 \
  -H "X-Frappe-Site-Name: $site" http://127.0.0.1:8000/api/method/ping >/dev/null
docker exec --workdir "$bench_path/sites" "$bench" "$bench_path/env/bin/python" /tmp/registry_bench_acceptance.py http \
  --base-url http://127.0.0.1:8000 --site "$site" --sites-path "$bench_path/sites" --idle-expiry "$idle_expiry"
printf '%s\n' 'Fresh install, migration, scoped database and HTTP acceptance passed.'

if [[ -n ${REGISTRY_BROWSER_PYTHON:-} ]]; then
  REGISTRY_BROWSER_ORIGIN="http://$(docker port "$bench" 8000/tcp)" \
    REGISTRY_BROWSER_SITE="$site" "$REGISTRY_BROWSER_PYTHON" tests/registry/browser_acceptance.py
fi
