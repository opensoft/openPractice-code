#!/bin/bash
# Run after the private TLS proxy and browser start. The parent trap owns teardown.
set -euo pipefail
[[ $# -ge 2 ]] || exit 2
issuer_host=localhost
case "${*:3}" in
  "--split-clients --native-staff"|"--split-clients --native-registrars"|\
  "--split-clients --native-registrars --staff-only"|"--split-clients --native-registrars --household")
    issuer_host=keycloak.test ;;
  ""|--staff-only|--household|--split-clients|"--split-clients --household"|"--split-clients --staff-only") ;;
  *) exit 2 ;;
esac
bench=$1
browser=$2
[[ $bench =~ ^openpractice-registry-t026-[a-f0-9]{16}-bench$ ]]
[[ $browser == "${bench%-bench}-browser" ]]
network=$(docker inspect -f '{{.HostConfig.NetworkMode}}' "$bench")
[[ $(docker network inspect -f '{{.Internal}}' "$network") == true ]]
[[ $(docker inspect -f '{{len .HostConfig.PortBindings}}' "$bench") == 0 ]]
bench_id=$(docker inspect -f '{{.Id}}' "$bench")
browser_network=$(docker inspect -f '{{.HostConfig.NetworkMode}}' "$browser")
[[ $browser_network == "container:$bench" || $browser_network == "container:$bench_id" ]]
image=sha256:7e66a96e4739239070aeaf72e4c5decf0f7f682cfc725b9f7ea2b336eaba38b3
docker run -d --pull=never --name "$bench-keycloak" \
    --network "container:$bench" --log-driver none -e "ISSUER_HOST=$issuer_host" \
    --tmpfs /opt/keycloak/data:rw,nosuid,nodev,uid=1000,gid=0,mode=0750,size=410m \
    --entrypoint /bin/bash "$image" -ec '
  mkdir -p /opt/keycloak/data/import
  until test -f /opt/keycloak/data/ready; do sleep 1; done
  exec /opt/keycloak/bin/kc.sh start-dev --http-host=127.0.0.1 --http-port=8800 \
    --hostname="https://$ISSUER_HOST:9444" --proxy-headers=xforwarded --import-realm
' >/dev/null
test "$(docker inspect --format '{{.HostConfig.LogConfig.Type}}' "$bench-keycloak")" = none
test "$(docker inspect --format '{{.Image}}' "$bench-keycloak")" = "$image"
python3 -I -B t026_realm.py "$bench" "$browser" "$bench-keycloak" "${@:3}"
docker exec -e "ISSUER_HOST=$issuer_host" "$bench" bash -ec '
  for i in $(seq 1 130); do
    if curl -fs --max-time 4 --cacert /tmp/registry-ca.crt "https://$ISSUER_HOST:9444/realms/portal-test/.well-known/openid-configuration" | grep -Fq "https://$ISSUER_HOST:9444/realms/portal-test"; then exit 0; fi
    sleep 1
  done
  exit 1'
echo 'STEP Keycloak 26.8.2 TLS realm ready with isolated users'
