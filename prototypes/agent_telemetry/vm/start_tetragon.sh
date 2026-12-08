#!/usr/bin/env bash
# Starts Tetragon in the telemetry VM, replacing any existing `tetragon` container. Run inside the VM:
#   limactl shell telemetry bash "$PWD/prototypes/agent_telemetry/vm/start_tetragon.sh"
set -euo pipefail

if [ "$(uname -s)" != "Linux" ]; then
  echo "Run this inside the VM: limactl shell telemetry bash <path to this script>" >&2
  exit 2
fi

# v1.8.0 manifest list (amd64 and arm64), released 2026-10-30.
IMAGE="quay.io/cilium/tetragon:v1.8.0@sha256:5ed9088a1582131d71b06c98e0d549a37a71ae63ab13aabefc7a47553c822a9d"
NAME="tetragon"
LOG_DIR="/var/log/tetragon"
LOG_FILE="$LOG_DIR/tetragon.log"
METRICS_PORT=2112
READY_TIMEOUT_SECONDS=120

docker rm --force "$NAME" >/dev/null 2>&1 || true

# Tetragon writes the export file with mode 600 by default; 644 lets the Lima user read it without sudo.
# Only INSPECT_EXEC_ID is exported from process environments, so the file contains no other variables.
docker run --detach --name "$NAME" \
  --pid=host --cgroupns=host --privileged \
  --publish "127.0.0.1:$METRICS_PORT:$METRICS_PORT" \
  --volume /sys/kernel/btf/vmlinux:/var/lib/tetragon/btf:ro \
  --volume "$LOG_DIR:$LOG_DIR" \
  "$IMAGE" \
  --export-filename="$LOG_FILE" \
  --export-file-perm=644 \
  --enable-process-environment-variables \
  --filter-environment-variables=INSPECT_EXEC_ID \
  --enable-ancestors=base \
  --enable-process-ns \
  --metrics-server=":$METRICS_PORT" \
  >/dev/null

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
