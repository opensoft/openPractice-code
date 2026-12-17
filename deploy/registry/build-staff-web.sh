#!/usr/bin/env bash
set -euo pipefail

cd "$(dirname "${BASH_SOURCE[0]}")/../.."
sdk=${1:?Provide the path to the Flutter SDK checkout}
expected=$(awk '$1 == "commit:" {print $2}' deploy/registry/runtime-lock.yml)
actual=$(git -C "$sdk" rev-parse HEAD)
if [[ ! $expected =~ ^[0-9a-f]{40}$ || $actual != "$expected" ]]; then
  printf 'Flutter commit mismatch. Expected %s, found %s.\n' "$expected" "$actual" >&2
  exit 1
fi

flutter="$sdk/bin/flutter"
assets="$PWD/src/open_practice/public/registry_staff"
verify="$PWD/deploy/registry/verify_image_source.py"
cd apps/registry_staff
"$flutter" pub get --enforce-lockfile
"$flutter" analyze --no-pub
"$flutter" test --no-pub
"$flutter" build web --release --no-pub --no-web-resources-cdn --pwa-strategy=none \
  --base-href /assets/open_practice/registry_staff/
python3 -B "$verify" --staff-build build/web
mkdir -p "$assets"
cp -R build/web/. "$assets/"
# Also check any retained files from earlier local builds.
python3 -B "$verify" --staff-build "$assets"
