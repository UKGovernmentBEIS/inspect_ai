#!/usr/bin/env bash
# Phase 1: orphans and daemons. Each case leaves a process that calls execve after its parent has
# exited and it has been reparented to the container's PID 1. Run inside the VM:
#   limactl shell telemetry bash "$PWD/prototypes/agent_telemetry/vm/spikes/orphans.sh"
set -euo pipefail
# shellcheck source=lib.sh
source "$(dirname "$0")/lib.sh"

EVENTS_OUT="$OUT_DIR/phase1-orphans.jsonl"
REGISTRATIONS_FILE="${EVENTS_OUT%.jsonl}-registrations.jsonl"
TIMEOUT='"/usr/bin/timeout", "-k", "5s", "30s"'

trap remove_spike_containers EXIT
remove_spike_containers
build_agent_image
start_registrations "$REGISTRATIONS_FILE"
container_id="$(start_container spike-orphans)"

declare -a names markers pids
run_case() {
  local name="$1" cmd="$2" marker result
  marker="$(new_marker)"
  result="$(run_exec "$container_id" "$marker" "$cmd")"
  printf '%-15s %s %s\n' "$name" "$marker" "$result"
  names+=("$name")
  markers+=("$marker")
  pids+=("$(jq -r .Pid <<<"$result")")
}

echo "Case            Marker                           ExecInspect"
run_case double-fork "[$TIMEOUT, \"/usr/local/bin/double_fork\", \"/bin/sleep\", \"1\"]"
# The daemon waits for a file that the next exec creates, then runs a command as work for it.
run_case nohup-daemon "[$TIMEOUT, \"sh\", \"-c\",
  \"nohup sh -c 'while [ ! -e /tmp/go ]; do sleep 0.2; done; exec /bin/echo work' >/dev/null 2>&1 &\"]"
sleep 1
run_case touch-go "[$TIMEOUT, \"touch\", \"/tmp/go\"]"
run_case setsid "[$TIMEOUT, \"setsid\", \"-f\", \"sh\", \"-c\", \"sleep 1; exec /bin/true\"]"

markers_json="$(printf '%s\n' "${markers[@]}" | jq -R . | jq -s -c .)"
echo
capture_events "$EVENTS_OUT" "$markers_json" "[\"$container_id\"]"

echo
echo "Events (marker = case index):"
summarize "$EVENTS_OUT" "$markers_json"

for i in "${!names[@]}"; do
  echo
  echo "${names[$i]} (marker ${i}, ExecInspect Pid ${pids[$i]}):"
  assess "$EVENTS_OUT" "${markers[$i]}" "$container_id" "${pids[$i]}"
done
