#!/usr/bin/env bash
# Start a throwaway OpenFGA (pinned) on Postgres 16 for the benchmark.
#   ./run-openfga.sh            # OpenFGA defaults (ListObjects: 1000 results, 3s deadline)
#   ./run-openfga.sh uncapped   # no result cap, 60s deadline
# With FGA_API_TOKEN set, the engine requires it as a preshared key, as in
# src/compose.yml; bench.py sends the same variable.
# Stop with: docker rm -f bench-fga bench-fga-pg && docker network rm bench-fga
set -euo pipefail
FGA_IMAGE=openfga/openfga:v1.23.1
URI='postgres://postgres@bench-fga-pg:5432/openfga?sslmode=disable'

docker network inspect bench-fga >/dev/null 2>&1 || docker network create bench-fga >/dev/null
if ! docker inspect bench-fga-pg >/dev/null 2>&1; then
  docker run -d --name bench-fga-pg --network bench-fga \
    -e POSTGRES_DB=openfga -e POSTGRES_USER=postgres -e POSTGRES_HOST_AUTH_METHOD=trust postgres:16 >/dev/null
  until docker exec bench-fga-pg pg_isready -U postgres >/dev/null 2>&1; do sleep 1; done
  sleep 2
  docker run --rm --network bench-fga "$FGA_IMAGE" migrate --datastore-engine postgres --datastore-uri "$URI"
fi

extra=()
if [[ "${1:-}" == "uncapped" ]]; then
  extra=(--listObjects-max-results 0 --listObjects-deadline 60s --request-timeout 65s)
fi
if [[ -n "${FGA_API_TOKEN:-}" ]]; then
  extra+=(--authn-method preshared --authn-preshared-keys "$FGA_API_TOKEN")
fi
docker rm -f bench-fga >/dev/null 2>&1 || true
docker run -d --name bench-fga --network bench-fga -p 8080:8080 -p 8081:8081 "$FGA_IMAGE" run \
  --datastore-engine postgres --datastore-uri "$URI" --playground-enabled=false "${extra[@]}" >/dev/null
until curl -sf localhost:8080/healthz >/dev/null; do sleep 1; done
echo "OpenFGA up on :8080 (${1:-defaults})"
