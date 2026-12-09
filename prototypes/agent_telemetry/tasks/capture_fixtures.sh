#!/usr/bin/env bash
# Phase 3: runs scenarios on the Engine API path while Tetragon records, and saves each run's
# registrations, Tetragon events and log summary to tests/telemetry/fixtures/scenarios/<name>/.
# Run from the repository root on macOS, with Tetragon started by start_tetragon.sh:
#   bash prototypes/agent_telemetry/tasks/capture_fixtures.sh [SCENARIO...]
set -euo pipefail

export DOCKER_CONTEXT="${DOCKER_CONTEXT:-lima-telemetry}"
export INSPECT_DOCKER_EXEC=api
export INSPECT_AGENT_TELEMETRY=1
CAPTURE="$PWD/prototypes/agent_telemetry/vm/capture_scenario.sh"
FIXTURES="tests/telemetry/fixtures/scenarios"
WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT

scenarios=("$@")
if [ ${#scenarios[@]} -eq 0 ]; then
  scenarios=(hello curl pip socket background forge replace_timeout io_uring parallel handoff)
fi

for name in "${scenarios[@]}"; do
  echo "== $name"
  out="$FIXTURES/$name"
  registrations="$WORK/$name.jsonl"
  position="$(limactl shell telemetry bash "$CAPTURE" start)"
  INSPECT_EXEC_REGISTRATIONS="$registrations" uv run inspect eval \
    "prototypes/agent_telemetry/tasks/scenarios.py@$name" \
    --display none --log-dir "$WORK/logs/$name"
  markers="$(jq -s -c '[.[] | select(.type == "register") | .marker]' "$registrations")"
  containers="$(jq -s -c '[.[] | .container_id // empty] | unique' "$registrations")"
  limactl shell telemetry bash "$CAPTURE" collect "$position" \
    "/tmp/agent-telemetry/phase3-$name.jsonl" "$markers" "$containers"
  mkdir -p "$out"
  cp "$registrations" "$out/registrations.jsonl"
  limactl copy "telemetry:/tmp/agent-telemetry/phase3-$name.jsonl" "$out/tetragon.jsonl"
  uv run python prototypes/agent_telemetry/tasks/summarize_log.py "$WORK/logs/$name"/*.eval \
    >"$out/log-summary.json"
done
