#!/usr/bin/env bash
set -euo pipefail

if [[ $(uname -s) != Linux ]]; then
  printf '%s\n' 'The pinned registry bench requires a Linux Docker runner.' >&2
  exit 1
fi

cd "$(dirname "${BASH_SOURCE[0]}")/../.."
lock=deploy/registry/runtime-lock.yml
target_revision=$(git rev-parse HEAD)
target_manifest=
local_image=
participation=false
case "$#:${1:-}" in
  0:) ;;
  3:--published-v16|4:--local-v16|4:--local-participation-v16)
    lock=deploy/registry/runtime-v16-lock.yml
    if [[ -n ${REGISTRY_UPGRADE_FROM:-}${REGISTRY_UPGRADE_SOURCE_IMAGE:-}${REGISTRY_UPGRADE_TARGET_IMAGE:-} ]]; then
      echo 'Do not mix legacy upgrade variables with a Frappe 16 run.' >&2
      exit 2
    fi
    target_manifest=$3
    [[ $target_manifest =~ ^[0-9a-f]{64}$ ]] || { echo 'Expected the SHA-256 of the approved app manifest.' >&2; exit 2; }
    if [[ $1 == --local-v16 || $1 == --local-participation-v16 ]]; then
      if [[ $1 == --local-participation-v16 ]]; then participation=true; fi
      [[ -z ${CI:-}${GITHUB_ACTIONS:-} && $2 =~ ^sha256:[0-9a-f]{64}$ ]] ||
        { echo 'Local image IDs are only for offline rehearsals outside CI.' >&2; exit 2; }
      target_revision=$4
      [[ $target_revision =~ ^[0-9a-f]{40}$ ]] && [[ $(git rev-parse --verify "$target_revision^{commit}") == "$target_revision" ]] ||
        { echo 'Provide the candidate commit for the local rehearsal.' >&2; exit 2; }
      local_image=$2
    fi
    ;;
  *) echo 'Use no arguments for the legacy bench or follow the Frappe 16 instructions in deploy/registry/README.md.' >&2; exit 2 ;;
esac
acceptance=tests/registry/bench_acceptance.py
fixture_manifest=tests/registry/fixtures/standalone.json
bench_fixture_manifest=/tmp/registry-standalone-fixture.json
site=registry.localhost
bench_path=/home/frappe/frappe-bench

# Optimized Python silently removes acceptance assertions.
check_assertions='import sys; sys.exit(0 if __debug__ else "Registry tests require Python assertions")'
python3 -B -c "$check_assertions"
if [[ -n ${REGISTRY_BROWSER_PYTHON:-} ]]; then
  "$REGISTRY_BROWSER_PYTHON" -B -c "$check_assertions"
fi
REGISTRY_BENCH_FIXTURE_MANIFEST="$fixture_manifest" python3 -B "$acceptance" lint-fixtures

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
proxy_image=$(lock_value tls_proxy)
expected_frappe=$(lock_value frappe_version)
expected_python=$(lock_value python_version)
expected_bench=$(lock_value bench_version)
idle_expiry=$(lock_value idle_expiry)
expected_apps=$(awk '
  /^  site_apps:[[:space:]]*$/ { listing=1; next }
  listing && /^    - / { sub(/\r$/, "", $2); print $2; next }
  listing { exit }
' "$lock")

for image in "$base_image" "$mariadb_image" "$redis_image" "$proxy_image"; do
  if [[ ! $image =~ @sha256:[0-9a-f]{64}$ || $image == *[[:space:]]* ]]; then
    printf 'The runtime lock must contain a digest-pinned image: %s\n' "$image" >&2
    exit 1
  fi
done

upgrade_revision=${REGISTRY_UPGRADE_FROM:-}
published_source=${REGISTRY_UPGRADE_SOURCE_IMAGE:-}
published_target=${REGISTRY_UPGRADE_TARGET_IMAGE:-}
if [[ -n $target_manifest ]]; then
  upgrade_revision=$(lock_value source_commit)
  published_source=$(lock_value source_image)
  repository=$(lock_value target_repository)
  [[ $upgrade_revision =~ ^[0-9a-f]{40}$ &&
     $published_source =~ ^acropensoftxfactoryqa\.azurecr\.io/apps/openpractice-release@sha256:[0-9a-f]{64}$ &&
     $repository == acropensoftxfactoryqa.azurecr.io/apps/open-practice-isolated-qa ]] ||
    { echo 'The Frappe 16 lock requires the exact upgrade source and QA repository.' >&2; exit 2; }
  if [[ -z $local_image ]]; then
    [[ $2 =~ ^sha256:[0-9a-f]{64}$ ]] || { echo 'Expected a published QA image digest.' >&2; exit 2; }
    published_target="$repository@$2"
  fi
fi
if [[ -z $upgrade_revision && ( -n $published_source || -n $published_target ) ]]; then
  echo 'Set REGISTRY_UPGRADE_FROM to the exact source commit when testing published upgrade images.' >&2
  exit 1
fi
if [[ -n $upgrade_revision ]]; then
  if [[ ! $upgrade_revision =~ ^[0-9a-f]{40}$ ]] ||
    [[ $(git rev-parse "$upgrade_revision^{commit}") != "$upgrade_revision" ]]; then
    echo 'REGISTRY_UPGRADE_FROM must identify an exact commit in the local repository.' >&2
    exit 1
  fi
fi

published_image_id() {
  local reference=$1 details
  local -a image_info
  if [[ ! $reference =~ ^[a-z0-9._:/-]+@sha256:[0-9a-f]{64}$ ]]; then
    echo 'Published upgrade images must use registry digest references.' >&2
    return 1
  fi
  if ! details=$(docker image inspect --format '{{println .Id}}{{println (printf "%s/%s" .Os .Architecture)}}{{range .RepoDigests}}{{println .}}{{end}}' -- "$reference"); then
    printf 'Pull the approved image before running acceptance: %s\n' "$reference" >&2
    return 1
  fi
  mapfile -t image_info <<< "$details"
  if [[ ! ${image_info[0]:-} =~ ^sha256:[0-9a-f]{64}$ || ${image_info[1]:-} != "$platform" ]] ||
    ! grep -Fxq -- "$reference" <<< "$details"; then
    printf 'The local image must match the requested repository digest and platform %s: %s\n' "$platform" "$reference" >&2
    return 1
  fi
  printf '%s\n' "${image_info[0]}"
}

verify_upgrade_image_source() {
  local container=$1 revision=$2
  local -a source_options=()
  if [[ -n ${3:-} ]]; then
    source_options=(--source-image "$3")
  elif [[ -n $target_manifest ]]; then
    source_options=(--manifest-sha256 "$target_manifest")
  fi
  docker cp "$container:$bench_path/apps/open_practice/." - |
    python3 -B deploy/registry/verify_image_source.py "$revision" "${source_options[@]}"
}

source_image_id=
target_image_id=
service_pull=()
if [[ -n $local_image ]]; then
  service_pull=(--pull=never)
  target_image_id=$(docker image inspect --format '{{.Id}}' -- "$local_image")
  [[ $target_image_id == "$local_image" && $(docker image inspect --format '{{.Os}}/{{.Architecture}}' -- "$local_image") == "$platform" ]]
  echo 'LOCAL REHEARSAL ONLY. The target has no verified registry digest.'
fi
if [[ -n $published_source ]]; then
  source_image_id=$(published_image_id "$published_source")
  printf 'Published upgrade source image: %s\n' "$published_source"
fi
if [[ -n $published_target ]]; then
  target_image_id=$(published_image_id "$published_target")
  printf 'Published upgrade target image: %s\n' "$published_target"
fi

work=$(mktemp -d)
suffix="${work##*.}"
prefix="openpractice-registry-${suffix,,}"
db="$prefix-db"
db_keys="$prefix-db-keys"
redis="$prefix-redis"
bench="$prefix-bench"
proxy="$prefix-proxy"
network="$prefix-net"
test_image="$prefix:bench"
upgrade_source_image="$prefix:upgrade-source"
upgrade_container="$prefix-upgrade"
upgrade_sites="$prefix-upgrade-sites"
tls_dir="$work/tls"
browser_trust_db=
show_failure_logs=1
bench_origin=https://127.0.0.1:8443

cleanup() {
  local result=$?
  set +e
  if (( result != 0 && show_failure_logs )); then
    docker exec "$bench" sh -c 'if test -f /tmp/registry-http.log; then tail -80 /tmp/registry-http.log; fi'
    docker logs --tail 35 "$db"
    docker logs --tail 20 "$proxy"
  fi
  if [[ -n $browser_trust_db ]]; then
    certutil -D -d "sql:$browser_trust_db" -n "$prefix" 2>/dev/null
  fi
  docker rm -f -v "$proxy" "$bench" "$redis" "$db" "$upgrade_container" >/dev/null 2>&1
  docker volume rm "$db_keys" "$upgrade_sites" >/dev/null 2>&1
  docker network rm "$network" >/dev/null 2>&1
  docker image rm "$test_image" "$upgrade_source_image" >/dev/null 2>&1
  rm -rf -- "$work"
  exit "$result"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

printf 'Runner checkout revision: %s\n' "$(git rev-parse HEAD)"
printf 'Target revision: %s\n' "$target_revision"
printf 'Pinned platform: %s\nFrappe image: %s\nMariaDB image: %s\nRedis image: %s\nTLS proxy image: %s\n' \
  "$platform" "$base_image" "$mariadb_image" "$redis_image" "$proxy_image"

if [[ -n $target_image_id ]]; then
  printf 'Using preloaded registry image ID: %s\n' "$target_image_id"
elif [[ -n ${REGISTRY_BROWSER_PYTHON:-} ]]; then
  # Test the same image recipe that packages the registry for PracticeLab.
  include_openhr=0
  if [[ -n $upgrade_revision ]]; then
    include_openhr=1
  fi
  docker build --platform "$platform" --pull \
    --file deploy/practicelab/Dockerfile \
    --build-arg "FRAPPE_BASE_IMAGE=$base_image" \
    --build-arg "INCLUDE_OPENHR=$include_openhr" \
    --build-arg INCLUDE_REGISTRY_STAFF=1 --tag "$test_image" .
else
  # Limit the standalone context to installable source. The HTTP probe is
  # injected into the disposable bench after the app is installed.
  cp pyproject.toml "$work/"
  cp -R src "$work/"
  docker build --platform "$platform" --pull \
    --file deploy/registry/Bench.Dockerfile \
    --build-arg "BENCH_IMAGE=$base_image" --tag "$test_image" "$work"
fi
if [[ -z $target_image_id ]]; then
  target_image_id=$(docker image inspect --format '{{.Id}}' "$test_image")
  printf 'Built registry image ID: %s\n' "$target_image_id"
fi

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
  browser_port=(-p 127.0.0.1::8443)
  network_options=()
fi
docker network create "${network_options[@]}" "$network" >/dev/null
docker volume create "$db_keys" >/dev/null
docker run --rm "${service_pull[@]}" --platform "$platform" --network none --entrypoint bash \
  --mount "type=volume,src=$db_keys,dst=/run/registry-db-keys" "$mariadb_image" -euo pipefail -c '
  umask 077
  key=$(od -v -An -N32 -tx1 /dev/urandom | tr -d "[:space:]")
  [[ ${#key} == 64 ]]
  printf "1;%s\n" "$key" > /run/registry-db-keys/keys
  chown mysql:mysql /run/registry-db-keys /run/registry-db-keys/keys
  chmod 0700 /run/registry-db-keys
  chmod 0400 /run/registry-db-keys/keys
'
database_tls=()
db_cert_dir="$work/database-tls"
if [[ -n $target_manifest ]]; then
  (
    umask 077
    mkdir "$db_cert_dir"
    cd "$db_cert_dir"
    openssl req -x509 -newkey rsa:2048 -nodes -days 1 -subj '/CN=Registry test database CA' \
      -addext 'basicConstraints=critical,CA:TRUE,pathlen:0' -addext 'keyUsage=critical,keyCertSign,cRLSign' \
      -keyout ca.key -out ca.crt
    openssl req -new -newkey rsa:2048 -nodes -subj '/CN=db' -keyout db.key -out db.csr
    openssl x509 -req -days 1 -sha256 -CA ca.crt -CAkey ca.key -CAcreateserial \
      -in db.csr -out db.crt -extfile <(printf '%s\n' 'basicConstraints=critical,CA:FALSE' \
      'subjectAltName=DNS:db' 'extendedKeyUsage=serverAuth' 'keyUsage=critical,digitalSignature,keyEncipherment')
    chmod 0644 ca.crt
    tar -cf - ca.crt db.crt db.key |
      docker run -i --rm --pull=never --platform "$platform" --network none --entrypoint bash \
        --mount "type=volume,src=$db_keys,dst=/run/registry-db-keys" "$mariadb_image" -euc '
          cd /run/registry-db-keys
          tar -xf -
          chown mysql:mysql ca.crt db.crt db.key
          chmod 0400 ca.crt db.crt db.key
        '
  )
  database_tls=(--ssl-ca=/run/registry-db-keys/ca.crt --ssl-cert=/run/registry-db-keys/db.crt
                --ssl-key=/run/registry-db-keys/db.key --require-secure-transport=ON)
fi

configure_db_tls() {
  [[ -n $target_manifest ]] || return 0
  docker cp "$db_cert_dir/ca.crt" "$1:/tmp/registry-db-ca.crt"
  docker exec "$1" bash -euc '
    umask 077
    test ! -e "$HOME/.my.cnf"
    printf "%s\n" "[client]" "ssl-ca=/tmp/registry-db-ca.crt" "ssl-verify-server-cert" > "$HOME/.my.cnf"
    bench set-config -g db_ssl_ca /tmp/registry-db-ca.crt
  '
}
docker run -d "${service_pull[@]}" --platform "$platform" --name "$db" --network "$network" --network-alias db \
  --mount "type=volume,src=$db_keys,dst=/run/registry-db-keys,readonly" \
  -e MARIADB_ROOT_PASSWORD="$REGISTRY_DB_ROOT_PASSWORD" "$mariadb_image" "${database_tls[@]}" \
  --character-set-server=utf8mb4 --collation-server=utf8mb4_unicode_ci \
  --plugin-load-add=file_key_management --file-key-management=FORCE_PLUS_PERMANENT \
  --file-key-management-filename=/run/registry-db-keys/keys --file-key-management-encryption-algorithm=AES_CTR \
  --innodb-encrypt-tables=FORCE --innodb-encryption-threads=1 --innodb-encrypt-log=ON \
  --encrypt-tmp-disk-tables=ON --encrypt-tmp-files=ON --encrypt-binlog=ON >/dev/null
docker run -d "${service_pull[@]}" --platform "$platform" --name "$redis" --network "$network" --network-alias redis \
  "$redis_image" >/dev/null
docker run -d --pull=never --platform "$platform" --name "$bench" --network "$network" "${browser_port[@]}" \
  -e REGISTRY_DB_ROOT_PASSWORD -e REGISTRY_TEST_PASSWORD \
  -e "REGISTRY_BENCH_FIXTURE_MANIFEST=$bench_fixture_manifest" "$target_image_id" sleep infinity >/dev/null
docker exec "$bench" env/bin/python -B -c "$check_assertions"
if [[ -n $upgrade_revision ]]; then
  verify_upgrade_image_source "$bench" "$target_revision"
fi

configure_db_tls "$bench"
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
if [[ -n $target_manifest ]]; then
  docker exec "$bench" bash -euc '
    client=(mariadb -h db -uroot -p"$REGISTRY_DB_ROOT_PASSWORD" -NBse)
    [[ $("${client[@]}" "SELECT @@GLOBAL.require_secure_transport") == 1 ]]
    "${client[@]}" "SHOW SESSION STATUS LIKE \"Ssl_cipher\"" |
      grep -Eq "^Ssl_cipher[[:space:]]+[^[:space:]]+"
  '
  echo 'PASS: MariaDB requires encrypted transport and the client verified the test database certificate.'
fi
docker exec "$redis" sh -euc '
  for attempt in $(seq 1 20); do
    if test "$(redis-cli ping 2>/dev/null)" = PONG; then exit 0; fi
    sleep 1
  done
  echo "Redis did not respond to PING." >&2
  exit 1
'
docker exec --user mysql "$db" sh -ec 'test -r /run/registry-db-keys/keys && test ! -w /run/registry-db-keys/keys'
docker exec --user nobody "$db" sh -ec 'test ! -r /run/registry-db-keys/keys'
docker exec "$bench" sh -ec 'test ! -e /run/registry-db-keys'
printf '%s\n' 'PASS: Only the database service mounts the per-run key volume, read-only. An unprivileged database container user cannot read it.'

actual_frappe=$(docker exec "$bench" env/bin/python -c 'import frappe; print(frappe.__version__)')
actual_python=$(docker exec "$bench" env/bin/python -c 'import platform; print(platform.python_version())')
actual_bench=$(docker exec "$bench" bench --version)
printf 'Running Frappe %s, Python %s, Bench %s\n' "$actual_frappe" "$actual_python" "$actual_bench"
[[ $actual_frappe == "$expected_frappe" && $actual_python == "$expected_python" && $actual_bench == "$expected_bench" ]] ||
  { echo 'Bench runtime versions differ from the selected lock.' >&2; exit 1; }

if [[ -n $upgrade_revision ]]; then
  upgrade_site=practicelab.localhost
  printf 'Rehearse registry upgrade from PracticeLab source %s.\n' "$upgrade_revision"
  if [[ -z $source_image_id ]]; then
    source_context="$work/practicelab-source"
    mkdir "$source_context"
    git archive "$upgrade_revision" | tar -x -C "$source_context"
    docker build --platform "$platform" --pull \
      --file "$source_context/deploy/practicelab/Dockerfile" --build-arg INCLUDE_OPENHR=1 \
      --tag "$upgrade_source_image" "$source_context"
    source_image_id=$(docker image inspect --format '{{.Id}}' "$upgrade_source_image")
  fi
  [[ $source_image_id != "$target_image_id" ]]
  printf 'Packaged PracticeLab upgrade source image ID: %s\n' "$source_image_id"
  printf 'Packaged PracticeLab upgrade target image ID: %s\n' "$target_image_id"
  docker volume create "$upgrade_sites" >/dev/null

  start_upgrade_container() {
    local image_id=$1
    docker run -d --pull=never --platform "$platform" --name "$upgrade_container" --network "$network" \
      --mount "type=volume,source=$upgrade_sites,target=$bench_path/sites" \
      -e REGISTRY_DB_ROOT_PASSWORD -e REGISTRY_TEST_PASSWORD \
      -e "REGISTRY_BENCH_FIXTURE_MANIFEST=$bench_fixture_manifest" "$image_id" sleep infinity >/dev/null
    [[ $(docker inspect --format '{{.Image}}' "$upgrade_container") == "$image_id" ]]
    docker exec "$upgrade_container" env/bin/python -B -c "$check_assertions"
    configure_db_tls "$upgrade_container"
    docker cp tests/registry/practicelab_upgrade.py "$upgrade_container:/tmp/practicelab_upgrade.py"
    docker cp "$acceptance" "$upgrade_container:/tmp/registry_bench_acceptance.py"
    docker cp "$fixture_manifest" "$upgrade_container:$bench_fixture_manifest"
  }

  start_upgrade_container "$source_image_id"
  if [[ -n $target_manifest ]]; then
    [[ $(docker exec "$upgrade_container" env/bin/python -B -c 'import frappe; print(frappe.__version__)') == "$(lock_value source_frappe)" ]] ||
      { echo 'Upgrade source Frappe version mismatch.' >&2; exit 1; }
  fi
  verify_upgrade_image_source "$upgrade_container" "$upgrade_revision" "$published_source"
  docker exec "$upgrade_container" bash -euc '
    site=$1
    bench set-config -g db_host db
    bench set-config -g redis_cache redis://redis:6379/0
    bench set-config -g redis_queue redis://redis:6379/1
    bench set-config -g redis_socketio redis://redis:6379/2
    printf "%s\n" frappe open_practice > sites/apps.txt
    (cd sites; ../env/bin/python /tmp/registry_bench_acceptance.py create-site --site "$site")
    bench --site "$site" set-config -p open_practice_practicelab 1
    bench --site "$site" set-config -p registry_bench_acceptance 1
    bench --site "$site" install-app open_practice
    cd sites
    ../env/bin/python /tmp/practicelab_upgrade.py seed --sites-path "$PWD"
  ' _ "$upgrade_site"

  docker cp tests/registry/billing_preflight.py "$upgrade_container:/tmp/billing_preflight.py"
  docker exec -i "$upgrade_container" bash -euc '
    cd sites
    ../env/bin/python /tmp/billing_preflight.py
  ' < deploy/registry/README.md

  docker cp "$upgrade_container:/tmp/practicelab-registry-upgrade.json" "$work/upgrade-receipt.json"
  docker rm -fv "$upgrade_container" >/dev/null
  start_upgrade_container "$target_image_id"
  docker exec -i "$upgrade_container" sh -ec 'umask 077; cat > /tmp/practicelab-registry-upgrade.json' \
    < "$work/upgrade-receipt.json"
  printf '%s\n' 'Replaced the PracticeLab source container with the registry candidate on the same sites volume.'
  docker exec "$upgrade_container" bash -euc '
    site=$1
    run_upgrade_fixture() (
      cd sites
      ../env/bin/python /tmp/practicelab_upgrade.py "$1" --sites-path "$PWD"
    )
    bench --site "$site" migrate --skip-search-index
    run_upgrade_fixture migrated
    bench --site "$site" migrate --skip-search-index
    run_upgrade_fixture replay
    mkdir -m 700 /home/frappe/registry-upgrade-anchor
    (cd sites; ../env/bin/python /tmp/registry_bench_acceptance.py configure-audit \
      --site "$site" --anchor-dir /home/frappe/registry-upgrade-anchor)
    run_upgrade_fixture handoff
  ' _ "$upgrade_site"
fi

printf '%s\n' 'Create fresh synthetic site, install open_practice, and migrate.'
docker cp "$acceptance" "$bench:/tmp/registry_bench_acceptance.py"
docker cp "$fixture_manifest" "$bench:$bench_fixture_manifest"
docker exec "$bench" bash -euc '
  site=$1
  bench set-config -g db_host db
  bench set-config -g redis_cache redis://redis:6379/0
  bench set-config -g redis_queue redis://redis:6379/1
  bench set-config -g redis_socketio redis://redis:6379/2
  printf "%s\n" frappe open_practice > sites/apps.txt
  (cd sites; ../env/bin/python /tmp/registry_bench_acceptance.py create-site --site "$site")
  bench --site "$site" set-config -p open_practice_practicelab 1
  bench --site "$site" install-app open_practice
  bench --site "$site" set-config -p registry_bench_acceptance 1
  mkdir -m 700 /home/frappe/registry-audit-anchor
  (cd sites; ../env/bin/python /tmp/registry_bench_acceptance.py configure-audit \
    --site "$site" --anchor-dir /home/frappe/registry-audit-anchor)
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

printf '%s\n' 'Verify frozen 837P reconstruction after an exporter change.'
docker exec "$bench" bench --site "$site" set-config -p allow_tests True
claim_test_log="$work/claim-batch-tests.log"
# Frappe 16 exits before discovery with --skip-test-records. Its discovery
# also imports the sandbox unit test, whose helper lives outside the app.
claim_env=()
claim_options=()
if [[ $actual_frappe == 15.* ]]; then
  claim_options+=(--skip-test-records)
else
  docker exec -i "$bench" sh -ec '
    umask 077
    mkdir -p /tmp/registry-tests/scripts/qbo_sandbox
    cat > /tmp/registry-tests/scripts/qbo_sandbox/sandbox_auth.py
  ' < scripts/qbo_sandbox/sandbox_auth.py
  claim_env+=(-e PYTHONPATH=/tmp/registry-tests)
fi
docker exec "${claim_env[@]}" "$bench" bench --site "$site" run-tests --app open_practice \
  --module open_practice.open_practice.doctype.openpractice_claim_batch.test_openpractice_claim_batch \
  "${claim_options[@]}" 2>&1 | tee "$claim_test_log"
# An exit code alone is insufficient. Require a nonempty successful test run.
if ! grep -Eq '^Ran [1-9][0-9]* tests? in ' "$claim_test_log" ||
    ! grep -Fxq 'OK' "$claim_test_log" || grep -q '^FAILED' "$claim_test_log"; then
  printf '%s\n' 'The required claim batch tests did not pass.' >&2
  exit 1
fi

# Load the synthetic probe only in the disposable HTTP bench, after image verification.
# The packaged registry directory need not be writable by the application account.
probe="$bench_path/apps/open_practice/src/open_practice/registry/_bench_acceptance.py"
docker exec "$bench" test ! -e "$probe"
docker cp "$acceptance" "$bench:$probe"
docker exec "$bench" cmp /tmp/registry_bench_acceptance.py "$probe"
if [[ -n $target_manifest ]]; then
  docker exec "$bench" bash -euc '
    mkdir -p sites/assets
    for manifest in assets.json assets-rtl.json; do
      if [[ ! -e sites/assets/$manifest && -f assets/$manifest ]]; then
        cp "assets/$manifest" "sites/assets/$manifest"
      fi
    done
    if [[ ! -e sites/assets/frappe ]]; then
      ln -s "$PWD/apps/frappe/frappe/public" sites/assets/frappe
    fi
    test -s sites/assets/assets.json
  '
fi
docker exec --workdir "$bench_path/sites" "$bench" "$bench_path/env/bin/python" /tmp/registry_bench_acceptance.py seed \
  --site "$site" --sites-path "$bench_path/sites" --idle-expiry "$idle_expiry"

# Fresh installs may mark historical patches as run. Invoke the upgrade patch on the legacy fixture.
docker exec "$bench" bench --site "$site" execute open_practice.patches.bind_registry_practices.execute
docker exec "$bench" bench --site "$site" migrate --skip-search-index
docker exec --workdir "$bench_path/sites" "$bench" "$bench_path/env/bin/python" /tmp/registry_bench_acceptance.py setup-binding \
  --site "$site" --sites-path "$bench_path/sites"

verify_storage() (
  local container=$1 site=$2
  printf 'Verify MariaDB encryption for %s.\n' "$site"
  encryption_counts=$(docker exec -i "$container" bash -euc '
    site=$1
    db_name=$(env/bin/python -c "import json, sys; print(json.load(open(sys.argv[1]))[\"db_name\"])" \
      "sites/$site/site_config.json")
    db_client=(mariadb -h db -uroot -p"$REGISTRY_DB_ROOT_PASSWORD" -NB "$db_name")
    legacy_tables=$("${db_client[@]}" -e "$2")
    if [[ $legacy_tables != NULL ]]; then
      printf "Convert legacy Frappe tables to InnoDB on %s.\n" "$site" >&2
      bench --site "$site" transform-database --table "$legacy_tables" --engine InnoDB --failfast </dev/null >&2
    fi
    "${db_client[@]}"
  ' _ "$site" "SELECT GROUP_CONCAT(TABLE_NAME ORDER BY TABLE_NAME) FROM information_schema.TABLES
  WHERE TABLE_SCHEMA = DATABASE() AND TABLE_TYPE = 'BASE TABLE' AND ENGINE <> 'InnoDB'" <<'SQL'
  SELECT COUNT(*), COALESCE(SUM(ENGINE = 'InnoDB'), 0) FROM information_schema.TABLES
  WHERE TABLE_SCHEMA = DATABASE() AND TABLE_TYPE = 'BASE TABLE';
  SELECT COUNT(*), COALESCE(SUM(e.ENCRYPTION_SCHEME > 0 AND e.CURRENT_KEY_VERSION > 0), 0)
  FROM information_schema.INNODB_SYS_TABLES AS t
  LEFT JOIN information_schema.INNODB_TABLESPACES_ENCRYPTION AS e ON e.SPACE = t.SPACE
  WHERE LEFT(t.NAME, CHAR_LENGTH(DATABASE()) + 1) = CONCAT(DATABASE(), '/');
  SELECT COUNT(*) FROM information_schema.PLUGINS
  WHERE PLUGIN_NAME = 'file_key_management' AND PLUGIN_STATUS = 'ACTIVE';
  SELECT @@GLOBAL.innodb_encrypt_tables, @@GLOBAL.innodb_encrypt_log,
         @@GLOBAL.encrypt_tmp_disk_tables, @@GLOBAL.encrypt_tmp_files, @@GLOBAL.encrypt_binlog;
SQL
  )
  read -r schema_tables innodb_tables dictionary_entries encrypted_entries active_plugin table_policy redo_policy \
    temp_table_policy temp_file_policy binlog_policy <<<"${encryption_counts//$'\n'/ }"
  if [[ $schema_tables -eq 0 || $schema_tables -ne $innodb_tables ||
        $dictionary_entries -lt $innodb_tables || $dictionary_entries -ne $encrypted_entries ||
        $active_plugin != 1 || $table_policy != FORCE || $redo_policy != 1 ||
        $temp_table_policy != 1 || $temp_file_policy != 1 || $binlog_policy != 1 ]]; then
    printf 'Registry storage encryption mismatch. Tables total/InnoDB: %s/%s. Dictionary total/encrypted: %s/%s. Plugin: %s. Policies: %s/%s/%s/%s/%s.\n' \
      "$schema_tables" "$innodb_tables" "$dictionary_entries" "$encrypted_entries" "$active_plugin" "$table_policy" \
      "$redo_policy" "$temp_table_policy" "$temp_file_policy" "$binlog_policy" >&2
    exit 1
  fi
  printf 'PASS: All %s tables for %s are encrypted in InnoDB (%s encrypted dictionary entries). Redo, temporary data and binlog encryption policies are enabled.\n' \
    "$schema_tables" "$site" "$encrypted_entries"
)

verify_storage "$bench" "$site"
if [[ -n $target_manifest ]]; then
  verify_storage "$upgrade_container" "$upgrade_site"
fi

if [[ -n ${REGISTRY_BROWSER_PYTHON:-} ]]; then
  docker exec "$bench" ln -sfn "$bench_path/apps/open_practice/src/open_practice/public" sites/assets/open_practice
  docker exec -d -e USE_PROXY=1 "$bench" bash -c '
    exec bench --site "$1" serve --port 8000 --noreload >/tmp/registry-http.log 2>&1
  ' _ "$site"
else
  docker exec -d "$bench" bash -c '
    exec env/bin/gunicorn --chdir sites --bind 127.0.0.1:8000 --workers 2 frappe.app:application \
      >/tmp/registry-http.log 2>&1
  '
fi

printf '%s\n' 'Issue a disposable loopback certificate and start the HTTPS proxy.'
(
  umask 077
  mkdir -p "$tls_dir/server"
  openssl req -x509 -newkey rsa:2048 -nodes -days 1 \
    -subj '/CN=openPractice registry acceptance CA' \
    -addext 'basicConstraints=critical,CA:TRUE,pathlen:0' \
    -addext 'keyUsage=critical,keyCertSign,cRLSign' \
    -keyout "$tls_dir/ca.key" -out "$tls_dir/ca.crt"
  openssl req -new -newkey rsa:2048 -nodes -subj '/CN=localhost' \
    -keyout "$tls_dir/server/server.key" -out "$tls_dir/server.csr"
  openssl x509 -req -days 1 -sha256 -CA "$tls_dir/ca.crt" -CAkey "$tls_dir/ca.key" -CAcreateserial \
    -in "$tls_dir/server.csr" -out "$tls_dir/server/server.crt" -extfile <(printf '%s\n' \
      'basicConstraints=critical,CA:FALSE' 'keyUsage=critical,digitalSignature,keyEncipherment' \
      'extendedKeyUsage=serverAuth' 'subjectAltName=DNS:localhost,IP:127.0.0.1,IP:::1')
  rm -f -- "$tls_dir/ca.key"
  chmod 644 "$tls_dir/ca.crt"
)
docker cp "$tls_dir/ca.crt" "$bench:/tmp/registry-ca.crt"
docker run -d "${service_pull[@]}" --platform "$platform" --name "$proxy" --network "container:$bench" --entrypoint nginx \
  --mount "type=bind,src=$PWD/deploy/registry/bench-nginx.conf,dst=/etc/nginx/nginx.conf,readonly" \
  --mount "type=bind,src=$tls_dir/server,dst=/run/registry-tls,readonly" \
  "$proxy_image" -g 'daemon off;' >/dev/null
docker exec "$bench" curl --fail --silent --show-error --retry 25 --retry-all-errors --retry-delay 2 \
  --cacert /tmp/registry-ca.crt "$bench_origin/api/method/ping" >/dev/null
if [[ $participation == true ]]; then
  # A separate local test. Never substitute this for the full acceptance job.
  [[ -n $local_image && -z ${CI:-} && -z ${GITHUB_ACTIONS:-} ]]
  docker cp tests/registry/participation_rehearsal.py "$bench:/tmp/participation_rehearsal.py"
  docker cp src/open_practice/participation_release.py "$bench:/tmp/participation_release.py"
  docker exec -e REGISTRY_TLS_CA=/tmp/registry-ca.crt -e "REGISTRY_BENCH_FRAPPE_VERSION=$expected_frappe" \
    --workdir "$bench_path/sites" "$bench" "$bench_path/env/bin/python" -u /tmp/participation_rehearsal.py \
    "$bench_origin" "$site" "$bench_path/sites"
  echo 'Focused synthetic participation rehearsal passed. The full registry suite is separate.'
  exit 0
fi

docker exec -e REGISTRY_TLS_CA=/tmp/registry-ca.crt -e "REGISTRY_BENCH_FRAPPE_VERSION=$expected_frappe" --workdir "$bench_path/sites" "$bench" \
  "$bench_path/env/bin/python" -u /tmp/registry_bench_acceptance.py http \
  --base-url "$bench_origin" --site "$site" --sites-path "$bench_path/sites" --idle-expiry "$idle_expiry"
printf '%s\n' 'Fresh install, migration, scoped database and HTTPS acceptance passed.'

if [[ -n ${REGISTRY_BROWSER_PYTHON:-} ]]; then
  browser_data="$tls_dir/chromium"
  browser_trust_db="$browser_data/pki/nssdb"
  # Chromium continues to prefer an existing legacy NSS directory.
  if [[ -d "$HOME/.pki/nssdb" ]]; then
    browser_trust_db="$HOME/.pki/nssdb"
  fi
  mkdir -p "$browser_trust_db"
  if [[ ! -f "$browser_trust_db/cert9.db" ]]; then
    certutil -N --empty-password -d "sql:$browser_trust_db"
  fi
  certutil -A -d "sql:$browser_trust_db" -n "$prefix" -t 'C,,' -i "$tls_dir/ca.crt"
  # The diagnostic scan reports only categories if a synthetic value appears.
  show_failure_logs=0
  REGISTRY_BROWSER_ORIGIN="https://127.0.0.1/" REGISTRY_BROWSER_SITE="$site" \
    PYTHONPATH="$PWD/src${PYTHONPATH:+:$PYTHONPATH}" \
    "$REGISTRY_BROWSER_PYTHON" tests/registry/browser_request_checks.py
  REGISTRY_BENCH_FRAPPE_VERSION="$expected_frappe" \
  REGISTRY_BROWSER_ORIGIN="https://$(docker port "$bench" 8443/tcp)" \
    REGISTRY_TLS_CA="$tls_dir/ca.crt" NODE_EXTRA_CA_CERTS="$tls_dir/ca.crt" XDG_DATA_HOME="$browser_data" \
    REGISTRY_DIAGNOSTIC_PATIENT_FILE="$work/diagnostic-patient-id" \
    PYTHONPATH="$PWD/src${PYTHONPATH:+:$PYTHONPATH}" \
    REGISTRY_BROWSER_SITE="$site" "$REGISTRY_BROWSER_PYTHON" tests/registry/browser_acceptance.py
  docker cp "$work/diagnostic-patient-id" "$bench:/tmp/diagnostic-patient-id"
  docker logs "$proxy" 2>&1 | docker exec -i --workdir "$bench_path/sites" "$bench" \
    "$bench_path/env/bin/python" /tmp/registry_bench_acceptance.py diagnostics \
    --site "$site" --sites-path "$bench_path/sites" --patient-ref-file /tmp/diagnostic-patient-id
fi
