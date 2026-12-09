#!/usr/bin/env bash
# Starts Tetragon in the telemetry VM, as the telemetry stack's `tetragon` service. Run inside the VM:
#   limactl shell telemetry bash "$PWD/prototypes/agent_telemetry/vm/start_tetragon.sh"
set -euo pipefail

if [ "$(uname -s)" != "Linux" ]; then
  echo "Run this inside the VM: limactl shell telemetry bash <path to this script>" >&2
  exit 2
fi

STACK="$(cd "$(dirname "$0")/../stack" && pwd)/compose.yaml"
NAME="tetragon"
LOG_FILE="/var/log/tetragon/tetragon.log"
METRICS_PORT=2112
READY_TIMEOUT_SECONDS=120

# Tetragon is a service of the telemetry stack, which loads the policies in stack/tetragon/policies
# at each start. A container named `tetragon` from before the stack is replaced.
managed="$(docker ps --all --quiet --filter "name=^${NAME}$" --filter "label=com.docker.compose.project=agent-telemetry")"
if [ -z "$managed" ] && docker inspect "$NAME" >/dev/null 2>&1; then
  docker stop --timeout 30 "$NAME" >/dev/null
  docker rm "$NAME" >/dev/null
fi
docker compose -f "$STACK" up --detach tetragon

tetragon_ready() {
  local status
  status="$(docker exec "$NAME" tetra status 2>/dev/null || true)"
  [[ "$status" == *"Health Status: running"* ]]
}

echo "Waiting for Tetragon to report ready..."
deadline=$((SECONDS + READY_TIMEOUT_SECONDS))
until tetragon_ready; do
  if [ "$(docker inspect --format '{{.State.Running}}' "$NAME" 2>/dev/null || echo false)" != "true" ]; then
    echo "Tetragon exited. Last log lines:" >&2
    docker logs --tail 50 "$NAME" >&2 || true
    exit 1
  fi
  if [ "$SECONDS" -ge "$deadline" ]; then
    echo "Tetragon was not ready after ${READY_TIMEOUT_SECONDS}s. Last log lines:" >&2
    docker logs --tail 50 "$NAME" >&2 || true
    exit 1
  fi
  sleep 2
done

docker exec "$NAME" tetra version --server
cat <<EOF
Tetragon is running.

Read events in the VM:
  docker exec $NAME tetra getevents -o compact
  tail -f $LOG_FILE | jq -c .

Read events from macOS:
  DOCKER_CONTEXT=lima-telemetry docker exec $NAME tetra getevents -o json

Read metrics in the VM:
  curl -s http://127.0.0.1:$METRICS_PORT/metrics
EOF
