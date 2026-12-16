#!/usr/bin/env bash
# Run the same isolated capture + restart against the image on both stores.
set -euo pipefail
image=${1:?pass a local image tag}
platform=${2:?pass a Docker platform, e.g. linux/amd64}
dist=${3:-dist}
net=
db=
ledger=
cleanup() {
  if [[ -n "$ledger" ]]; then
    docker logs --tail 40 "$ledger" || true
    docker rm -fv "$ledger" >/dev/null || true
  fi
  if [[ -n "$db" ]]; then docker rm -fv "$db" >/dev/null || true; fi
  if [[ -n "$net" ]]; then docker network rm "$net" >/dev/null || true; fi
}
trap cleanup EXIT

probe() {
  local address
  address=$(docker port "$ledger" 8000/tcp)
  # Docker's bridge makes a localhost browser a remote dashboard client.
  local key
  key=${SMOKE_PAIRING_KEY:-}
  if [[ -z "$key" ]]; then
    for _ in {1..60}; do
      if key=$(docker exec "$ledger" cat /home/agenticledger/.agenticledger/pairing.key 2>/dev/null); then break; fi
      sleep 1
    done
  fi
  test -n "$key"
  SMOKE_PAIRING_KEY="$key" python3 scripts/verify_release.py --dist "$dist" --port "${address##*:}" "$@"
}

check_store() {
  ledger=$(docker run --detach --platform "$platform" --network "$net" \
    --publish 127.0.0.1::8000 "$@" "$image")
  probe
  docker restart "$ledger" >/dev/null
  probe --after-restart
  docker rm -fv "$ledger" >/dev/null
  ledger=
}

net=$(docker network create "ledger-smoke-$$-$RANDOM")
check_store
db=$(docker run --detach --network "$net" --network-alias db \
  --env POSTGRES_PASSWORD=smoke --env POSTGRES_DB=ledger "${POSTGRES_IMAGE:-postgres:16-alpine}")
for _ in {1..45}; do
  if docker exec "$db" pg_isready -h 127.0.0.1 -U postgres -d ledger; then break; fi
  sleep 1
done
# Exercise explicit dashboard access as well as automatic pairing.
SMOKE_PAIRING_KEY=$(openssl rand -hex 32)
check_store --env AGENTICLEDGER_API_KEY="$SMOKE_PAIRING_KEY" \
  --env AGENTICLEDGER_DSN=postgresql://postgres:smoke@db/ledger
# A silent fallback to SQLite would also pass a basic readiness probe.
test "$(docker exec "$db" psql -U postgres -d ledger -Atc \
  "SELECT count(*) FROM agent_events WHERE session_id = 'ledger-demo'")" = 1
