#!/bin/bash
# Use only with the fresh registry bench and its internal Docker network.
set -euo pipefail
bench=$1
[[ $bench =~ ^openpractice-registry-t026-[a-f0-9]{16}-bench$ ]]
network=$(docker inspect -f '{{.HostConfig.NetworkMode}}' "$bench")
[[ $(docker network inspect -f '{{.Internal}}' "$network") == true ]]
[[ $(docker inspect -f '{{len .HostConfig.PortBindings}}' "$bench") == 0 ]]
docker run -d --pull=never --name "$bench-mail" --network "container:$bench" \
    --log-driver none --read-only --tmpfs /tmp:rw,nosuid,nodev,size=32m \
    sha256:9d85d6bd20c834ec2b7d08ff97976af7b13e2330d9c56ecade4a231dcd3481ba \
    --smtp 127.0.0.1:1025 --listen 127.0.0.1:8025 --database /tmp/mailpit.db \
    --disable-version-check --smtp-disable-rdns --quiet >/dev/null
docker cp t026_mail.py "$bench:/tmp/t026_mail.py"
docker exec "$bench" bench --site registry.localhost set-config t026_invitation_inbox mailpit
